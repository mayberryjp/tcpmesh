"""Linux TCP_INFO socket metrics."""

import socket
import struct
import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class Metric:
    """TCP_INFO field location, encoding, and presentation."""

    offset: int
    encoding: str
    unit: str | None = None
    divisor: int = 1


# Offsets are from Linux's stable UAPI struct tcp_info. Times are in microseconds.
METRICS = {
    "rtt_ms": Metric(68, "I", "ms", 1000),
    "rtt_variation_ms": Metric(72, "I", "ms", 1000),
    "retransmission_timeout_ms": Metric(8, "I", "ms", 1000),
    "unacknowledged_segments": Metric(24, "I"),
    "lost_segments": Metric(32, "I"),
    "retransmitted_segments": Metric(36, "I"),
    "total_retransmissions": Metric(100, "I"),
    "congestion_window_segments": Metric(80, "I"),
    "delivery_rate_bytes_per_second": Metric(160, "Q", "B/s"),
    "bytes_acknowledged": Metric(120, "Q", "B"),
    "bytes_received": Metric(128, "Q", "B"),
    "receiver_window_limited_ms": Metric(176, "Q", "ms", 1000),
    "send_buffer_limited_ms": Metric(184, "Q", "ms", 1000),
    "path_mtu_bytes": Metric(60, "I", "B"),
    "send_mss_bytes": Metric(16, "I", "B"),
    "receive_mss_bytes": Metric(20, "I", "B"),
}

TCPMetrics = dict[str, int | float | None]
TCP_INFO_SIZE = 192


def empty_metrics() -> TCPMetrics:
    """Represent a disconnected socket or unavailable measurements."""
    return dict.fromkeys(METRICS)


def parse_tcp_info(data: bytes) -> TCPMetrics:
    """Decode fields present in the kernel's possibly shortened TCP_INFO response."""
    values = empty_metrics()
    for name, metric in METRICS.items():
        fmt = "=" + metric.encoding
        if len(data) >= metric.offset + struct.calcsize(fmt):
            value = struct.unpack_from(fmt, data, metric.offset)[0]
            values[name] = value if metric.divisor == 1 else value / metric.divisor
    return values


def supported() -> bool:
    """Return whether this platform exposes Linux's TCP_INFO socket option."""
    return sys.platform == "linux" and hasattr(socket, "TCP_INFO")


def read_tcp_info(conn: socket.socket) -> TCPMetrics:
    """Sample an active Linux TCP socket."""
    option = getattr(socket, "TCP_INFO", None)
    if not supported() or not isinstance(option, int):
        raise OSError("Linux TCP_INFO is unavailable on this platform")
    data = conn.getsockopt(socket.IPPROTO_TCP, option, TCP_INFO_SIZE)
    if not data:
        raise OSError("kernel returned an empty TCP_INFO response")
    return parse_tcp_info(data)
