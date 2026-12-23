"""Classification of peer connection and probe failures."""

import errno
import socket
from enum import StrEnum


class FailureKind(StrEnum):
    """Why a peer stopped being reachable or answered a probe incorrectly."""

    REFUSED = "refused"
    UNREACHABLE = "unreachable"
    CONNECT_TIMEOUT = "connect_timeout"
    PROBE_TIMEOUT = "probe_timeout"
    KEEPALIVE_TIMEOUT = "keepalive_timeout"
    RESET = "reset"
    CLOSED = "closed"
    CORRUPT = "corrupt"
    PROTOCOL = "protocol"
    OTHER = "other"


class ProbeIntegrityError(ValueError):
    """A probe or echo whose content does not match its SHA-256 digest."""


_UNREACHABLE_ERRNOS = {
    errno.ENETUNREACH,
    errno.EHOSTUNREACH,
    errno.ENETDOWN,
    getattr(errno, "EHOSTDOWN", errno.EHOSTUNREACH),
}


def classify_failure(exc: BaseException, connecting: bool = False) -> FailureKind:
    """Map an exception raised on a peer socket to a failure kind.

    ``connecting`` distinguishes a connect attempt timing out from an established
    connection timing out, which the kernel reports when TCP keepalive gives up.
    """
    if isinstance(exc, ProbeIntegrityError):
        return FailureKind.CORRUPT
    if isinstance(exc, ValueError):
        return FailureKind.PROTOCOL
    if isinstance(exc, ConnectionRefusedError):
        return FailureKind.REFUSED
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return FailureKind.RESET
    if isinstance(exc, TimeoutError):
        return FailureKind.CONNECT_TIMEOUT if connecting else FailureKind.KEEPALIVE_TIMEOUT
    if isinstance(exc, socket.gaierror):
        return FailureKind.UNREACHABLE
    if isinstance(exc, OSError) and exc.errno in _UNREACHABLE_ERRNOS:
        return FailureKind.UNREACHABLE
    return FailureKind.OTHER
