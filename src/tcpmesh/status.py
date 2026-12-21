"""Thread-safe registry of the latest per-peer status values for the status API."""

import threading
import time
from dataclasses import dataclass, field, replace

from tcpmesh.tcp_info import TCPMetrics, empty_metrics

Address = tuple[str, int]


@dataclass
class PeerStatus:
    """Most recent known status values for a single peer."""

    name: str
    connected: bool = False
    latency_ms: float | None = None
    disconnect_count: int = 0
    last_update: float | None = None
    tcp_info: TCPMetrics = field(default_factory=empty_metrics)


class StatusRegistry:
    """Stores the latest per-peer status, updated by the mesh and read by the API.

    Updates arrive from several daemon threads while the API server reads them
    concurrently, so every access is guarded by a lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._peers: dict[Address, PeerStatus] = {}

    def register(self, address: Address, name: str) -> None:
        """Register a peer, or refresh its display name, before monitoring starts."""
        with self._lock:
            entry = self._peers.get(address)
            if entry is None:
                self._peers[address] = PeerStatus(name=name)
            else:
                entry.name = name

    def set_connected(self, address: Address, connected: bool) -> None:
        """Record the most recent connection status for a peer."""
        with self._lock:
            self._touch(address).connected = connected

    def set_latency(self, address: Address, latency_ms: float) -> None:
        """Record the most recent latency measurement for a peer."""
        with self._lock:
            self._touch(address).latency_ms = latency_ms

    def set_disconnect_count(self, address: Address, count: int) -> None:
        """Record the most recent disconnect count for a peer."""
        with self._lock:
            self._touch(address).disconnect_count = count

    def set_tcp_info(self, address: Address, values: TCPMetrics) -> None:
        """Record one snapshot, or unavailable values after a disconnect."""
        with self._lock:
            self._touch(address).tcp_info = values.copy()

    def snapshot(self) -> list[PeerStatus]:
        """Return copies of all peer statuses for lock-free reading by callers."""
        with self._lock:
            return [replace(entry, tcp_info=entry.tcp_info.copy()) for entry in self._peers.values()]

    def _touch(self, address: Address) -> PeerStatus:
        """Return the peer entry (creating a fallback-named one) and stamp it."""
        entry = self._peers.get(address)
        if entry is None:
            host, port = address
            entry = PeerStatus(name=f"{host}_{port}")
            self._peers[address] = entry
        entry.last_update = time.time()
        return entry
