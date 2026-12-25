"""How much this process asks of Supabase: requests and bytes, per table.

The Free Plan is limited by egress (bytes answered) and by log ingestion (roughly one log line per request), and
neither is visible from inside the application, so a costly read can run for weeks unnoticed. Every request of
`SupabaseConn` is counted here, in memory only: nothing is ever written to the database, nothing here can fail or
slow a request, and a warning never pauses anything. Once an hour the totals go to the server log as one line
(`message: supabase_usage`); `snapshot()` is what the Usage page shows.

The counts cover this process since it started. The API and the Research worker are separate processes, and so is
each extra instance, so the sum of their lines is the whole; Supabase's own usage page stays the authority.
Research_Agent/src/csg/db_usage.py and Outreach_Agent/src/outreach/db_usage.py are the same file.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

EGRESS_LIMIT_BYTES = 5_000_000_000
LOG_LIMIT_BYTES = 1_000_000_000
# What one API request adds to the logs. Measured once (1.18 GB over the requests of that cycle), not published.
LOG_BYTES_PER_REQUEST = 750
WARN_SHARE = 0.60
ALERT_SHARE = 0.80
SUMMARY_SECONDS = 3600.0
# A projection from a few minutes would mostly measure the start-up.
MIN_PROJECTION_SECONDS = 3600.0
MONTH_SECONDS = 30 * 24 * 3600.0


class Meter:
    def __init__(self, clock: Any = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._started = self._summarised = clock()
        self._tables: dict[str, list[int]] = {}      # table -> [requests, bytes answered]

    def record(self, table: str, response_bytes: int) -> None:
        with self._lock:
            row = self._tables.setdefault(table, [0, 0])
            row[0] += 1
            row[1] += response_bytes
            due = self._clock() - self._summarised >= SUMMARY_SECONDS
            if due:
                self._summarised = self._clock()
        if due:
            self._log_summary()

    def snapshot(self) -> dict[str, Any]:
        """Totals since the process started, the costliest tables first, and what a month at this rate would be."""
        with self._lock:
            elapsed = max(0.0, self._clock() - self._started)
            tables = [{"table": t, "requests": n, "bytes": b} for t, (n, b) in self._tables.items()]
        tables.sort(key=lambda r: (-r["bytes"], -r["requests"], r["table"]))
        requests = sum(r["requests"] for r in tables)
        total = sum(r["bytes"] for r in tables)
        month = MONTH_SECONDS / elapsed if elapsed >= MIN_PROJECTION_SECONDS else None
        egress = round(total * month) if month else None
        logs = round(requests * month * LOG_BYTES_PER_REQUEST) if month else None
        return {
            "since_seconds": round(elapsed), "requests": requests, "bytes": total, "tables": tables,
            "projected_month": {"egress_bytes": egress, "log_bytes": logs} if month else None,
            "limits": {"egress_bytes": EGRESS_LIMIT_BYTES, "log_bytes": LOG_LIMIT_BYTES},
            "level": level(egress, logs),
        }

    def _log_summary(self) -> None:
        snap = self.snapshot()
        snap["tables"] = snap["tables"][:8]
        severity = "INFO" if snap["level"] in ("ok", "unknown") else "WARNING"
        # Straight to stderr: the servers configure no logging level, so an info record would be dropped. Cloud Run
        # reads a JSON line and its severity as they are.
        print(json.dumps({"severity": severity, "message": "supabase_usage", **snap}, separators=(",", ":")),
              file=sys.stderr, flush=True)


def level(egress: Optional[float], logs: Optional[float]) -> str:
    """`ok`, `warn` (60% of a limit projected), `alert` (80%), or `unknown` before there is a projection."""
    if egress is None or logs is None:
        return "unknown"
    share = max(egress / EGRESS_LIMIT_BYTES, logs / LOG_LIMIT_BYTES)
    return "alert" if share >= ALERT_SHARE else "warn" if share >= WARN_SHARE else "ok"


METER = Meter()


def observe(response: Any) -> None:
    """Count one answered request. Bytes are what came over the wire (compressed body plus headers). Never raises."""
    try:
        name = response.request.url.path.partition("/rest/v1/")[2] or "?"
        headers = sum(len(k) + len(v) + 4 for k, v in response.headers.raw)
        METER.record(name, response.num_bytes_downloaded + headers)
    except Exception:  # counting is a nicety; the request it watches is not
        logger.debug("could not count a Supabase request", exc_info=True)


def snapshot() -> dict[str, Any]:
    return METER.snapshot()
