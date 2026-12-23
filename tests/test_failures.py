"""Tests for peer failure classification."""

import errno
import socket

import pytest

from tcpmesh.failures import FailureKind, ProbeIntegrityError, classify_failure


@pytest.mark.parametrize(
    ("exc", "connecting", "expected"),
    [
        (ConnectionRefusedError(), True, FailureKind.REFUSED),
        (ConnectionResetError(), False, FailureKind.RESET),
        (BrokenPipeError(), False, FailureKind.RESET),
        (TimeoutError(), True, FailureKind.CONNECT_TIMEOUT),
        (TimeoutError(), False, FailureKind.KEEPALIVE_TIMEOUT),
        (OSError(errno.EHOSTUNREACH, "no route"), True, FailureKind.UNREACHABLE),
        (OSError(errno.ENETUNREACH, "network unreachable"), True, FailureKind.UNREACHABLE),
        (socket.gaierror(), True, FailureKind.UNREACHABLE),
        (ProbeIntegrityError("hash"), False, FailureKind.CORRUPT),
        (ValueError("bad frame"), False, FailureKind.PROTOCOL),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), False, FailureKind.PROTOCOL),
        (OSError(errno.EIO, "io"), False, FailureKind.OTHER),
    ],
)
def test_classify_failure(exc: BaseException, connecting: bool, expected: FailureKind) -> None:
    assert classify_failure(exc, connecting=connecting) is expected
