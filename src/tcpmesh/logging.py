"""Logging helpers shared across the service."""

import logging
import sys


def configure_logging(level: str = "INFO") -> None:
    """Configure root logging to emit structured lines to stdout."""
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
        force=True,
    )


def get_logger(name: str) -> logging.Logger:
    """Return a named logger."""
    return logging.getLogger(name)
