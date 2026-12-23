"""HTTP status API and web dashboard for the mesh.

Served from one port:

* ``/`` — the web dashboard for browsers (``Accept: text/html``); for any other
  client it returns the JSON status document, as it always has.
* ``/status`` — structured per-peer values, the current outage and last failure,
  plus a flat ``indicators`` map such as ``{"farm_status": "OK"}``.
* ``/status.txt`` (or ``?format=text``) — one keyword line per value, e.g.
  ``farm_status: OK``, suitable for keyword-match monitors.
* ``/stats`` — probe counts, latency percentiles, success rate, and uptime over a
  rolling ``?window=`` such as ``24h`` or ``30d``.
* ``/outages`` — recorded outages with their classified cause, newest first.
* ``/history`` — bucketed latency percentiles and failures for charting; ``?bucket=``
  (e.g. ``1h``) sets the bucket size.
"""

import json
import threading
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

from tcpmesh.history import HistoryStore, parse_window, window_label
from tcpmesh.logging import get_logger
from tcpmesh.status import PeerStatus, StatusRegistry

log = get_logger(__name__)

JSON_TYPE = "application/json; charset=utf-8"
TEXT_TYPE = "text/plain; charset=utf-8"
HTML_TYPE = "text/html; charset=utf-8"
MAX_OUTAGE_LIMIT = 1000


class BadRequest(ValueError):
    """A request that cannot be served, with the HTTP status to report."""

    def __init__(self, message: str, code: int = 400) -> None:
        super().__init__(message)
        self.code = code


@cache
def dashboard_html() -> bytes:
    """Return the bundled single-page dashboard."""
    return files("tcpmesh").joinpath("web", "index.html").read_bytes()


def _status_word(peer: PeerStatus) -> str:
    """Return the keyword-friendly health word for a peer."""
    return "OK" if peer.connected else "FAIL"


def _peer_payload(peer: PeerStatus, history: HistoryStore | None = None) -> dict[str, Any]:
    """Serialize one peer's latest values for the JSON response."""
    payload: dict[str, Any] = {
        "name": peer.name,
        "status": _status_word(peer),
        "connected": peer.connected,
        "latency_ms": None if peer.latency_ms is None else round(peer.latency_ms),
        "disconnect_count": peer.disconnect_count,
        "last_update": peer.last_update,
        "tcp_info": peer.tcp_info,
    }
    if history is not None:
        payload["outage"] = history.current_outage(peer.name)
        payload["last_failure"] = history.last_failure(peer.name)
    return payload


def _dump(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, indent=2).encode("utf-8")


def build_json(
    registry: StatusRegistry, site_name: str, history: HistoryStore | None = None
) -> bytes:
    """Build the JSON status document."""
    peers = registry.snapshot()
    return _dump(
        {
            "site": site_name,
            "peers": [_peer_payload(peer, history) for peer in peers],
            "indicators": {f"{peer.name}_status": _status_word(peer) for peer in peers},
        }
    )


def build_text(
    registry: StatusRegistry, site_name: str, history: HistoryStore | None = None
) -> bytes:
    """Build the plain-text keyword document."""
    lines: list[str] = []
    for peer in registry.snapshot():
        latency = "-" if peer.latency_ms is None else str(round(peer.latency_ms))
        lines.append(f"{peer.name}_status: {_status_word(peer)}")
        lines.append(f"{peer.name}_connected: {str(peer.connected).lower()}")
        lines.append(f"{peer.name}_latency_ms: {latency}")
        lines.append(f"{peer.name}_disconnect_count: {peer.disconnect_count}")
        if history is not None:
            failure = history.last_failure(peer.name)
            lines.append(f"{peer.name}_last_failure: {failure['reason'] if failure else '-'}")
        for name, value in peer.tcp_info.items():
            lines.append(f"{peer.name}_tcp_info_{name}: {'-' if value is None else value}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _peer_names(registry: StatusRegistry, requested: str | None) -> list[str]:
    names = [peer.name for peer in registry.snapshot()]
    if requested is None:
        return names
    if requested not in names:
        raise BadRequest(f"unknown peer {requested!r}", 404)
    return [requested]


def build_stats(
    registry: StatusRegistry,
    site_name: str,
    history: HistoryStore,
    window_seconds: int,
    peer: str | None = None,
) -> bytes:
    """Build rolling-window statistics for each peer."""
    return _dump(
        {
            "site": site_name,
            "window": window_label(window_seconds),
            "window_seconds": window_seconds,
            "max_window_seconds": history.retention_seconds,
            "persistent": history.persistent,
            "peers": history.stats(_peer_names(registry, peer), window_seconds),
        }
    )


def build_outages(
    registry: StatusRegistry,
    site_name: str,
    history: HistoryStore,
    window_seconds: int,
    peer: str | None = None,
    limit: int = 100,
) -> bytes:
    """Build the outage history for the window, newest first."""
    names = _peer_names(registry, peer)
    outages = history.outages(window_seconds, peer=peer, limit=limit)
    return _dump(
        {
            "site": site_name,
            "window": window_label(window_seconds),
            "window_seconds": window_seconds,
            "truncated": len(outages) >= limit,
            "outages": [outage for outage in outages if outage["peer"] in names],
        }
    )


def build_history(
    registry: StatusRegistry,
    site_name: str,
    history: HistoryStore,
    window_seconds: int,
    peer: str | None = None,
    bucket_seconds: int | None = None,
) -> bytes:
    """Build bucketed latency percentiles and failure counts for charting."""
    try:
        series = history.series(_peer_names(registry, peer), window_seconds, bucket_seconds)
    except ValueError as exc:
        raise BadRequest(str(exc)) from exc
    return _dump(
        {
            "site": site_name,
            "window": window_label(window_seconds),
            "window_seconds": window_seconds,
            **series,
        }
    )


class _StatusHandler(BaseHTTPRequestHandler):
    """Serves the dashboard and the JSON and plain-text status documents."""

    server_version = "tcpmesh-status/1.0"

    def do_GET(self) -> None:  # noqa: N802 (name mandated by BaseHTTPRequestHandler)
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        fmt = query.get("format", [""])[0].lower()
        server = cast(StatusHTTPServer, self.server)

        try:
            if path == "/" and not fmt and "text/html" in self.headers.get("Accept", ""):
                self._respond(200, HTML_TYPE, dashboard_html())
            elif path in {"/", "/status", "/status.txt"}:
                if path.endswith(".txt") or fmt in {"text", "txt"}:
                    body = build_text(server.registry, server.site_name, server.history)
                    self._respond(200, TEXT_TYPE, body)
                else:
                    body = build_json(server.registry, server.site_name, server.history)
                    self._respond(200, JSON_TYPE, body)
            elif path in {"/stats", "/outages", "/history"}:
                self._respond(200, JSON_TYPE, self._history_document(path, query, server))
            else:
                self._respond(404, TEXT_TYPE, b"not found\n")
        except BadRequest as exc:
            self._respond(exc.code, JSON_TYPE, _dump({"error": str(exc)}))

    @staticmethod
    def _history_document(
        path: str, query: dict[str, list[str]], server: "StatusHTTPServer"
    ) -> bytes:
        maximum = server.history.retention_seconds
        try:
            window = parse_window(query.get("window", [window_label(maximum)])[0], maximum)
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc
        peer = query.get("peer", [None])[0]
        args = (server.registry, server.site_name, server.history, window, peer)
        if path == "/stats":
            return build_stats(*args)
        if path == "/history":
            bucket_text = query.get("bucket", [None])[0]
            try:
                bucket = None if bucket_text is None else parse_window(bucket_text, window, "bucket")
            except ValueError as exc:
                raise BadRequest(str(exc)) from exc
            return build_history(*args, bucket_seconds=bucket)
        try:
            limit = int(query.get("limit", ["100"])[0])
        except ValueError as exc:
            raise BadRequest("limit must be an integer") from exc
        return build_outages(*args, limit=max(1, min(limit, MAX_OUTAGE_LIMIT)))

    def _respond(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """Route the handler's access logging to the module logger at debug level."""
        log.debug("status api %s", format % args)


class StatusHTTPServer(ThreadingHTTPServer):
    """HTTP server that shares a status registry and history with its request handlers."""

    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        registry: StatusRegistry,
        site_name: str,
        history: HistoryStore | None = None,
    ) -> None:
        super().__init__(address, _StatusHandler)
        self.registry = registry
        self.site_name = site_name
        self.history = history or HistoryStore()


def serve(
    registry: StatusRegistry,
    host: str,
    port: int,
    site_name: str,
    history: HistoryStore | None = None,
) -> None:
    """Run the status API server, blocking until the process exits."""
    server = StatusHTTPServer((host, port), registry, site_name, history)
    log.info("Status API listening on %s:%s", host, port)
    server.serve_forever()


def start(
    registry: StatusRegistry,
    host: str,
    port: int,
    site_name: str,
    history: HistoryStore | None = None,
) -> threading.Thread:
    """Start the status API server in a daemon thread and return the thread."""
    thread = threading.Thread(
        target=serve,
        args=(registry, host, port, site_name, history),
        name="status-api",
        daemon=True,
    )
    thread.start()
    return thread
