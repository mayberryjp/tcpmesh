"""Rolling window of probe results and outage history, persisted in SQLite."""

import math
import re
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

from tcpmesh.failures import FailureKind
from tcpmesh.logging import get_logger

log = get_logger(__name__)

PRUNE_INTERVAL = 3600
SERIES_BUCKETS = 120
MIN_BUCKET = 60
MIN_DEFAULT_BUCKET = 300
MAX_BUCKETS = 2000
PERCENTILES = (50, 90, 95, 99)
_WINDOW_RE = re.compile(r"^(\d+)([mhd])$")
_UNITS = {"m": 60, "h": 3600, "d": 86400}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS probes (
    peer TEXT NOT NULL,
    ts REAL NOT NULL,
    ok INTEGER NOT NULL,
    latency_ms REAL,
    size_bytes INTEGER,
    failure TEXT
);
CREATE INDEX IF NOT EXISTS probes_peer_ts ON probes (peer, ts);
CREATE TABLE IF NOT EXISTS outages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    peer TEXT NOT NULL,
    started REAL NOT NULL,
    ended REAL,
    updated REAL NOT NULL,
    reason TEXT NOT NULL,
    last_reason TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 1,
    interrupted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS outages_peer_started ON outages (peer, started);
"""


def parse_window(text: str, maximum: int, name: str = "window") -> int:
    """Parse a duration such as ``30m``, ``24h`` or ``7d`` into seconds, capped at ``maximum``."""
    match = _WINDOW_RE.match(text.strip().lower())
    if match is None or int(match.group(1)) == 0:
        raise ValueError(f"invalid {name} {text!r}; use a number and m, h or d, e.g. 24h")
    return min(int(match.group(1)) * _UNITS[match.group(2)], maximum)


def window_label(seconds: int) -> str:
    """Format a window in seconds using its largest whole unit (hours up to two days)."""
    for unit in ("d", "h", "m"):
        if seconds % _UNITS[unit] == 0 and (unit != "d" or seconds >= 2 * _UNITS["d"]):
            return f"{seconds // _UNITS[unit]}{unit}"
    return f"{seconds}s"


def percentile(sorted_values: list[float], q: float) -> float | None:
    """Return the q-th percentile using linear interpolation between closest ranks."""
    if not sorted_values:
        return None
    position = (len(sorted_values) - 1) * q / 100
    lower = math.floor(position)
    upper = math.ceil(position)
    fraction = position - lower
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction


def _rounded(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


class HistoryStore:
    """Records probes and outages per peer and answers rolling-window queries.

    Probe results and outages are kept for ``retention_days`` in SQLite so they
    survive restarts. Storage failures are logged and never raised, so a full
    disk cannot interrupt peer monitoring.
    """

    def __init__(
        self,
        path: str = ":memory:",
        retention_days: int = 30,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.retention_seconds = retention_days * 86400
        self.persistent = False
        self._clock = clock
        self._lock = threading.Lock()
        self._open: dict[str, int] = {}
        self._last_prune = 0.0
        self._db = self._connect(path or ":memory:")
        self._initialize()

    def _connect(self, path: str) -> sqlite3.Connection:
        try:
            db = sqlite3.connect(path, check_same_thread=False)
            if path != ":memory:":
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")
            db.executescript(_SCHEMA)
            self.persistent = path != ":memory:"
            return db
        except sqlite3.Error as exc:
            log.warning(
                "Could not open history database %s (%s); history will not survive restarts",
                path,
                exc,
            )
            db = sqlite3.connect(":memory:", check_same_thread=False)
            db.executescript(_SCHEMA)
            return db

    def _initialize(self) -> None:
        """Close outages left open by a previous run, since their end is unknown."""
        with self._lock:
            self._execute(
                "UPDATE outages SET ended = updated, interrupted = 1 WHERE ended IS NULL"
            )
            self._prune(self._clock())

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor | None:
        try:
            cursor = self._db.execute(sql, params)
            self._db.commit()
            return cursor
        except sqlite3.Error as exc:
            log.error("History database error: %s", exc)
            return None

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        try:
            return self._db.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            log.error("History database error: %s", exc)
            return []

    def _prune(self, now: float) -> None:
        cutoff = now - self.retention_seconds
        self._execute("DELETE FROM probes WHERE ts < ?", (cutoff,))
        self._execute("DELETE FROM outages WHERE ended IS NOT NULL AND ended < ?", (cutoff,))
        self._last_prune = now

    def record_success(
        self,
        peer: str,
        latency_ms: float,
        size_bytes: int | None = None,
        ts: float | None = None,
    ) -> None:
        """Record a verified echo and end any outage in progress."""
        now = self._clock() if ts is None else ts
        with self._lock:
            self._execute(
                "INSERT INTO probes (peer, ts, ok, latency_ms, size_bytes) VALUES (?, ?, 1, ?, ?)",
                (peer, now, latency_ms, size_bytes),
            )
            outage_id = self._open.pop(peer, None)
            if outage_id is not None:
                self._execute(
                    "UPDATE outages SET ended = ?, updated = ? WHERE id = ?",
                    (now, now, outage_id),
                )
            if now - self._last_prune >= PRUNE_INTERVAL:
                self._prune(now)

    def record_failure(
        self,
        peer: str,
        kind: FailureKind,
        probe_failed: bool = False,
        size_bytes: int | None = None,
        ts: float | None = None,
    ) -> None:
        """Record a failure, starting an outage or extending the one in progress.

        ``probe_failed`` marks a probe that was sent and never validly answered;
        failed connection attempts are only counted against the outage.
        """
        now = self._clock() if ts is None else ts
        with self._lock:
            if probe_failed:
                self._execute(
                    "INSERT INTO probes (peer, ts, ok, size_bytes, failure) VALUES (?, ?, 0, ?, ?)",
                    (peer, now, size_bytes, kind.value),
                )
            outage_id = self._open.get(peer)
            if outage_id is None:
                cursor = self._execute(
                    "INSERT INTO outages (peer, started, updated, reason, last_reason)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (peer, now, now, kind.value, kind.value),
                )
                if cursor is not None and cursor.lastrowid is not None:
                    self._open[peer] = cursor.lastrowid
            else:
                self._execute(
                    "UPDATE outages SET updated = ?, last_reason = ?, failures = failures + 1"
                    " WHERE id = ?",
                    (now, kind.value, outage_id),
                )

    def stats(self, peers: list[str], window_seconds: int) -> list[dict[str, Any]]:
        """Return probe, latency-percentile, and uptime statistics per peer for the window."""
        now = self._clock()
        start = now - window_seconds
        return [self._peer_stats(peer, now, start) for peer in peers]

    def _peer_stats(self, peer: str, now: float, start: float) -> dict[str, Any]:
        with self._lock:
            rows = self._query(
                "SELECT ok, latency_ms FROM probes WHERE peer = ? AND ts >= ?", (peer, start)
            )
            first_rows = self._query(
                "SELECT MIN(ts) FROM probes WHERE peer = ?"
                " UNION ALL SELECT MIN(started) FROM outages WHERE peer = ?",
                (peer, peer),
            )
            outage_rows = self._outage_rows(peer, start)
        latencies = sorted(float(row[1]) for row in rows if row[0] and row[1] is not None)
        successes = sum(1 for row in rows if row[0])
        failures = len(rows) - successes
        first_seen = [float(row[0]) for row in first_rows if row[0] is not None]
        observed_from = max(start, min(first_seen)) if first_seen else None
        observed = None if observed_from is None else max(now - observed_from, 0.0)
        downtime = sum(
            max(0.0, (row["ended"] or now) - max(row["started"], start)) for row in outage_rows
        )
        uptime = None
        if observed:
            uptime = round(max(0.0, 100 * (1 - min(downtime, observed) / observed)), 3)
        latency: dict[str, float | None] = {
            "min": _rounded(latencies[0] if latencies else None),
            "avg": _rounded(sum(latencies) / len(latencies) if latencies else None),
            "max": _rounded(latencies[-1] if latencies else None),
        }
        for q in PERCENTILES:
            latency[f"p{q}"] = _rounded(percentile(latencies, q))
        causes = Counter(row["reason"] for row in outage_rows)
        return {
            "name": peer,
            "probes": len(rows),
            "successes": successes,
            "failures": failures,
            "success_rate": round(100 * successes / len(rows), 3) if rows else None,
            "uptime_percent": uptime,
            "observed_seconds": None if observed is None else round(observed),
            "outages": len(outage_rows),
            "downtime_seconds": round(downtime),
            "outages_by_reason": dict(causes),
            "latency_ms": latency,
        }

    def _outage_rows(
        self, peer: str | None, start: float, limit: int | None = None
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, peer, started, ended, updated, reason, last_reason, failures, interrupted"
            " FROM outages WHERE (ended IS NULL OR ended >= ?)"
        )
        params: list[Any] = [start]
        if peer is not None:
            sql += " AND peer = ?"
            params.append(peer)
        sql += " ORDER BY started DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        keys = (
            "id", "peer", "started", "ended", "updated", "reason", "last_reason", "failures",
            "interrupted",
        )
        return [dict(zip(keys, row, strict=True)) for row in self._query(sql, tuple(params))]

    def outages(
        self, window_seconds: int, peer: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Return outages overlapping the window, newest first."""
        now = self._clock()
        with self._lock:
            rows = self._outage_rows(peer, now - window_seconds, limit)
        return [
            {
                "id": row["id"],
                "peer": row["peer"],
                "started": round(row["started"], 3),
                "ended": None if row["ended"] is None else round(row["ended"], 3),
                "ongoing": row["ended"] is None,
                "duration_seconds": round((row["ended"] or now) - row["started"], 3),
                "reason": row["reason"],
                "last_reason": row["last_reason"],
                "failures": row["failures"],
                "interrupted": bool(row["interrupted"]),
            }
            for row in rows
        ]

    def series(
        self, peers: list[str], window_seconds: int, bucket_seconds: int | None = None
    ) -> dict[str, Any]:
        """Return per-bucket latency percentiles and failure counts for charting.

        Buckets are aligned to multiples of their size since the epoch, so hourly
        buckets start on the hour and keep their boundaries between requests.
        """
        now = self._clock()
        bucket = bucket_seconds or max(
            MIN_DEFAULT_BUCKET, math.ceil(window_seconds / SERIES_BUCKETS)
        )
        if bucket < MIN_BUCKET or window_seconds / bucket > MAX_BUCKETS:
            raise ValueError(
                f"bucket must be at least {MIN_BUCKET // 60}m and give at most {MAX_BUCKETS} "
                "buckets for the window"
            )
        start = math.floor((now - window_seconds) / bucket) * bucket
        count = math.ceil((now - start) / bucket)
        result: dict[str, list[dict[str, Any]]] = {}
        for peer in peers:
            with self._lock:
                rows = self._query(
                    "SELECT ts, ok, latency_ms FROM probes WHERE peer = ? AND ts >= ? ORDER BY ts",
                    (peer, start),
                )
            groups: list[list[float]] = [[] for _ in range(count)]
            failed = [0] * count
            for ts, ok, latency in rows:
                index = min(int((ts - start) / bucket), count - 1)
                if ok and latency is not None:
                    groups[index].append(float(latency))
                elif not ok:
                    failed[index] += 1
            points = []
            for index, values in enumerate(groups):
                values.sort()
                points.append(
                    {
                        "t": round(start + index * bucket),
                        "n": len(values),
                        "failures": failed[index],
                        "p50": _rounded(percentile(values, 50)),
                        "p95": _rounded(percentile(values, 95)),
                        "max": _rounded(values[-1] if values else None),
                    }
                )
            result[peer] = points
        return {"start": round(start), "end": round(now), "bucket_seconds": bucket, "peers": result}

    def current_outage(self, peer: str) -> dict[str, Any] | None:
        """Return the outage in progress for a peer, if any."""
        with self._lock:
            outage_id = self._open.get(peer)
            if outage_id is None:
                return None
            rows = self._query(
                "SELECT started, reason, last_reason, failures FROM outages WHERE id = ?",
                (outage_id,),
            )
        if not rows:
            return None
        started, reason, last_reason, failures = rows[0]
        return {
            "started": round(started, 3),
            "reason": reason,
            "last_reason": last_reason,
            "failures": failures,
        }

    def last_failure(self, peer: str) -> dict[str, Any] | None:
        """Return the most recent failure kind and time recorded for a peer."""
        with self._lock:
            rows = self._query(
                "SELECT last_reason, updated FROM outages WHERE peer = ?"
                " ORDER BY updated DESC LIMIT 1",
                (peer,),
            )
        if not rows:
            return None
        return {"reason": rows[0][0], "time": round(rows[0][1], 3)}

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._db.close()
