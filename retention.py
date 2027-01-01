"""Retention for the poll log, notifications and resolved incidents (issue #54).

Limits (0 turns a limit off; whichever is hit first applies):
  SKYFARER_LOG_MAX_DAYS    30    poll_log rows older than this are deleted
  SKYFARER_LOG_MAX_MB      200   poll_log size cap (oldest deleted first)
  SKYFARER_SAVED_MAX_DAYS  365   finished notifications and resolved incidents
  SKYFARER_SAVED_MAX_MB    2048  finished notifications size cap (oldest first)

Never removed: open incidents, pending notifications, incidents that still have
a pending notification or a held alert, and the newest row of any size-capped table.
Deleting an incident also deletes its updates, tickets and notifications (the
schema's ON DELETE CASCADE); incidents are only removed when they are resolved
and past the age limit.
Each cull is logged with what and how much.
"""

import logging
import os
import time

log = logging.getLogger("skyfarer.retention")

MB = 1024 * 1024
MB_MAX = 1_048_576


def parse_mb(value) -> int | None:
    """Whole megabytes from 1 to MB_MAX, or None."""
    text = str(value).strip() if value is not None else ""
    if not (text.isascii() and text.isdigit()):
        return None
    n = int(text)
    return n if 1 <= n <= MB_MAX else None


def _float(name, default):
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return float(default)


def limits():
    return {
        "log_days": _float("SKYFARER_LOG_MAX_DAYS", 30),
        "log_bytes": int(_float("SKYFARER_LOG_MAX_MB", 200) * MB),
        "saved_days": _float("SKYFARER_SAVED_MAX_DAYS", 365),
        "saved_bytes": int(_float("SKYFARER_SAVED_MAX_MB", 2048) * MB),
    }


def cap_table(cur, table, time_col, where, max_bytes):
    """Delete the oldest rows matching `where` until their total size is under
    max_bytes. The newest matching row is never deleted. Returns rows deleted."""
    if max_bytes <= 0:
        return 0
    cur.execute(f"""
        DELETE FROM {table} WHERE id IN (
            SELECT id FROM (
                SELECT id, total,
                       COALESCE(SUM(bytes) OVER (ORDER BY {time_col}, id
                                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS before
                FROM (
                    SELECT r.id, r.{time_col}, pg_column_size(r.*) AS bytes,
                           SUM(pg_column_size(r.*)) OVER () AS total
                    FROM {table} r WHERE {where}
                ) sized
            ) ranked
            WHERE total > %s AND before < total - %s
              AND id <> (SELECT id FROM {table} WHERE {where}
                         ORDER BY {time_col} DESC, id DESC LIMIT 1)
        )""", (max_bytes, max_bytes))
    return cur.rowcount


def cull(conn, now=None, feed_guids=None):
    """Apply every limit once. `conn` is a psycopg2 connection; the caller commits.

    `feed_guids` is the set of entry IDs in the last complete feed read. Resolved
    incidents are deleted only if none of their IDs is in it: a deleted incident
    still listed by a provider would come back as new and notify again. With no
    complete read (None, e.g. on the first cycle or after a feed error), resolved
    incidents are kept this time."""
    lim = limits()
    removed = {}
    with conn.cursor() as cur:
        if lim["log_days"] > 0:
            cur.execute("DELETE FROM poll_log WHERE polled_at < NOW() - %s * INTERVAL '1 day'",
                        (lim["log_days"],))
            if cur.rowcount:
                removed["poll log (age)"] = cur.rowcount
        n = cap_table(cur, "poll_log", "polled_at", "TRUE", lim["log_bytes"])
        if n:
            removed["poll log (size)"] = n

        finished = "status <> 'pending'"
        if lim["saved_days"] > 0:
            cur.execute(f"DELETE FROM notifications WHERE {finished} AND created_at < NOW() - %s * INTERVAL '1 day'",
                        (lim["saved_days"],))
            if cur.rowcount:
                removed["notifications (age)"] = cur.rowcount
            if feed_guids is None:
                log.info("retention: resolved incidents kept (no complete feed read)")
            else:
                cur.execute("""
                    DELETE FROM incidents i
                    WHERE i.state = 'resolved' AND i.resolved_at < NOW() - %s * INTERVAL '1 day'
                      AND NOT EXISTS (SELECT 1 FROM notifications n
                                      WHERE n.incident_id = i.id AND n.status = 'pending')
                      AND NOT EXISTS (SELECT 1 FROM held_alerts h WHERE h.incident_id = i.id)
                      AND i.guid <> ALL(%s)
                      AND NOT EXISTS (SELECT 1 FROM incident_updates u
                                      WHERE u.incident_id = i.id AND u.guid = ANY(%s))""",
                            (lim["saved_days"], list(feed_guids), list(feed_guids)))
                if cur.rowcount:
                    removed["resolved incidents (age)"] = cur.rowcount
        n = cap_table(cur, "notifications", "created_at", finished, lim["saved_bytes"])
        if n:
            removed["notifications (size)"] = n
    for what, count in removed.items():
        log.info("retention: removed %d %s", count, what)
    return removed


def run(get_conn, now=None, feed_guids=None):
    """Open a connection, apply the limits, commit. Errors are logged, not raised."""
    try:
        with get_conn() as conn:
            return cull(conn, now=now, feed_guids=feed_guids)
    except Exception:
        log.exception("retention cull failed")
        return {}


class Hourly:
    """Runs `run` at most once an hour (checked from the poll loop)."""

    def __init__(self, every=3600):
        self.every = every
        self.last = 0.0

    def due(self, now=None):
        now = time.time() if now is None else now
        if now - self.last >= self.every:
            self.last = now
            return True
        return False
