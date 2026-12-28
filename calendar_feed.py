"""GH #52: a read-only calendar feed (iCal, RFC 5545) of scheduled maintenance.

The link is GET /calendar/<token>.ics. It serves maintenance events only, never
tokens, settings or other incidents. A feed token is refused everywhere else,
and a revoked or unknown link gets a 404 at once."""
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, abort

import db
import settings

bp = Blueprint("calendar", __name__)

PAST_DAYS = 30
DEFAULT_LENGTH = timedelta(hours=1)
NO_END_NOTE = "End time not published; shown as one hour."
FOLD_OCTETS = 75


def _stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _escape(text: str) -> str:
    return (str(text).replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n")
            .replace("\r", "\\n"))


def _fold(line: str) -> list[str]:
    """Split a content line into 75-octet pieces; continuation lines start with a space."""
    out, current, size = [], "", 0
    limit = FOLD_OCTETS
    for ch in line:
        octets = len(ch.encode("utf-8"))
        if size + octets > limit:
            out.append(current)
            current, size, limit = " " + ch, 1 + octets, FOLD_OCTETS
        else:
            current += ch
            size += octets
    out.append(current)
    return out


def _event(row: dict, now: datetime) -> list[str]:
    start = row["detected_at"]
    end = row.get("scheduled_until")
    note = ""
    if end is None or end <= start:
        end = start + DEFAULT_LENGTH
        note = NO_END_NOTE
    state = "Resolved" if row.get("state") == "resolved" else "Scheduled or in progress"
    description = f"{row['region']}. {state}."
    if note:
        description += f" {note}"
    lines = [
        "BEGIN:VEVENT",
        f"UID:{_escape(row['guid'])}@skyfarer",
        f"DTSTAMP:{_stamp(now)}",
        f"DTSTART:{_stamp(start)}",
        f"DTEND:{_stamp(end)}",
        f"SUMMARY:{_escape(row['provider'] + ': ' + row['region'] + ': ' + row['title'])}",
        f"DESCRIPTION:{_escape(description)}",
    ]
    if row.get("link"):
        lines.append(f"URL:{_escape(row['link'])}")
    lines.append("END:VEVENT")
    return lines


def build_ics(rows: list[dict], now: datetime) -> bytes:
    """The feed text for these maintenance rows. CRLF line ends, UTC times."""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Skyfarer//Scheduled maintenance//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Scheduled maintenance",
    ]
    for row in rows:
        lines.extend(_event(row, now))
    lines.append("END:VCALENDAR")
    folded = [piece for line in lines for piece in _fold(line)]
    return ("\r\n".join(folded) + "\r\n").encode("utf-8")


def maintenance_rows(conn, providers, now: datetime) -> list[dict]:
    """Past 30 days and upcoming maintenance, open or resolved, for the feed's
    providers (None = every provider on the watch list)."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT guid, provider, region, title, link, state, detected_at, scheduled_until
              FROM incidents
             WHERE is_maintenance
               AND (state = 'open' OR detected_at >= %s)
               AND (%s::text[] IS NULL OR provider = ANY(%s::text[]))
             ORDER BY detected_at, id
        """, (now - timedelta(days=PAST_DAYS), providers, providers))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


@bp.get("/calendar/<name>")
def calendar_feed(name: str):
    if not name.endswith(".ics"):
        abort(404)
    token = name[: -len(".ics")]
    now = datetime.now(timezone.utc)
    with db.get_conn() as conn:
        feed = settings.calendar_feed_by_token(conn, token)
        if feed is None:
            abort(404)
        settings.touch_calendar_feed(conn, feed["id"])
        rows = maintenance_rows(conn, feed["providers"], now)
    body = build_ics(rows, now)
    response = Response(body, mimetype="text/calendar")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Disposition"] = 'inline; filename="skyfarer-maintenance.ics"'
    return response
