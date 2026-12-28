"""
custom_feeds.py
~~~~~~~~~~~~~~~
Status feeds an admin adds by address (Settings > Providers and regions).
Each is a Statuspage-style page, read the same way as the built-in ones.

The name is how a feed's incidents, mutes and history rows are filed, so a
rename moves them with it. Incident IDs use the feed's number, which never
changes.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from psycopg2.extras import Json, RealDictCursor

import db
import feeds

NAME_LIMIT = 40
PART_LIMIT = 400


def base_url(address: str) -> str:
    """The page address from whatever was typed: the page itself or one of its
    /api/v2/*.json addresses."""
    address = (address or "").strip()
    parts = urlsplit(address)
    if (parts.scheme != "https" or not parts.hostname or parts.username
            or parts.password or parts.query or parts.fragment or len(address) > 300):
        raise feeds.FeedProblem("Use an https:// address with no sign-in or query in it.")
    path = parts.path.split("/api/v2")[0].rstrip("/")
    return f"https://{parts.netloc.lower()}{path}"


def components(base: str) -> list[str]:
    """The page's component names, or [] if it lists none or can't be read."""
    try:
        data = feeds.fetch_https_json(f"{base}/api/v2/components.json")
        names = [" ".join(str(c.get("name") or "").split())
                 for c in data["components"] if not c.get("group")]
    except (feeds.FeedProblem, KeyError, TypeError, AttributeError):
        return []
    # GitHub lists its own web address as a component.
    return list(dict.fromkeys(n for n in names if n and not n.startswith("Visit www.")))[:PART_LIMIT]


def probe(address: str) -> dict:
    """Check there is a feed at this address. Raises FeedProblem if not."""
    base = base_url(address)
    data = feeds.fetch_https_json(f"{base}/api/v2/incidents.json")
    if not isinstance(data, dict) or not isinstance(data.get("incidents"), list):
        raise feeds.FeedProblem("That address answers, but not with a status feed.")
    page = data.get("page") if isinstance(data.get("page"), dict) else {}
    return {"url": base, "name": str(page.get("name") or urlsplit(base).hostname),
            "components": components(base)}


def rows(conn) -> list[dict]:
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("""SELECT id, name, url, enabled, components, selected, created_at
                         FROM status_feeds ORDER BY id""")
        return [dict(r) for r in cur.fetchall()]


def load(conn) -> tuple:
    return tuple(feeds.CustomFeed(name=r["name"], env="", default_url=r["url"],
                                  feed_id=r["id"], enabled=r["enabled"],
                                  selected=tuple(r["selected"]))
                 for r in rows(conn))


def _clean_name(name: str) -> str:
    return " ".join((name or "").split())


def name_problem(name: str, taken: list[str], reserved: list[str]) -> str | None:
    """Why this name can't be used. ':' and ';' separate entries in the poll
    log's list of feed errors, and '<name> API' is an account API there."""
    if not name or len(name) > NAME_LIMIT:
        return f"A feed name needs 1 to {NAME_LIMIT} characters."
    if ":" in name or ";" in name:
        return "A feed name can't contain : or ;."
    low = name.casefold()
    used = {n.casefold() for n in (*taken, *reserved, "all")}
    used |= {f"{n} api" for n in used}
    if low in used or f"{low} api" in used:
        return f"The name {name} is already used."
    return None


def add(conn, found: dict, reserved: list[str]) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(77706)")
    existing = rows(conn)
    if any(r["url"] == found["url"] for r in existing):
        raise feeds.FeedProblem("That feed is already on the list.")
    wanted = _clean_name(found["name"].replace(":", " ").replace(";", " "))[:NAME_LIMIT - 4]
    name, number = wanted or "Status page", 1
    while name_problem(name, [r["name"] for r in existing], reserved):
        number += 1
        name = f"{wanted or 'Status page'} {number}"
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO status_feeds (name, url, components, selected)
                       VALUES (%s, %s, %s, %s)""",
                    (name, found["url"], Json(found["components"]), Json(["*"])))
    return name


def update(conn, row: dict, *, name: str, enabled: bool, selected: list[str]) -> list[str]:
    """Store the changes to one feed; returns them in words."""
    old, lines = row["name"], []
    if name != old:
        with conn.cursor() as cur:
            cur.execute("UPDATE incidents SET provider = %s WHERE guid LIKE %s",
                        (name, f"feed{row['id']}:%"))
        _move_mute(conn, old, name)
        lines.append(f"{old} renamed to {name}")
    if enabled != row["enabled"]:
        lines.append(f"{name} turned {'on' if enabled else 'off'}")
    if sorted(selected) != sorted(row["selected"]):
        shown = "everything" if "*" in selected else ", ".join(selected) or "nothing"
        lines.append(f"{name} now watches {shown}")
    if lines:
        with conn.cursor() as cur:
            cur.execute("""UPDATE status_feeds SET name = %s, enabled = %s, selected = %s
                            WHERE id = %s""", (name, enabled, Json(selected), row["id"]))
    return lines


def remove(conn, feed_id: int) -> str | None:
    """Remove a feed. Its open incidents are closed without notices, since
    nothing would ever close them; past ones stay in history."""
    row = next((r for r in rows(conn) if r["id"] == feed_id), None)
    if not row:
        return None
    for guid, incident in db.get_open_guids(conn).items():
        if guid.startswith(f"feed{feed_id}:"):
            db.mark_resolved(conn, guid)
            with conn.cursor() as cur:
                cur.execute("DELETE FROM held_alerts WHERE incident_id = %s", (incident["id"],))
    _move_mute(conn, row["name"], None)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM status_feeds WHERE id = %s", (feed_id,))
    return row["name"]


def _move_mute(conn, old: str, new: str | None) -> None:
    config = db.pause_settings(conn)
    mutes = dict(config.get("mutes") or {})
    if old not in mutes:
        return
    until = mutes.pop(old)
    if new:
        mutes[new] = until
    db.save_pause_settings(conn, {**config, "mutes": mutes})


def save_components(conn, feed_id: int, names: list[str]) -> None:
    if names:  # a failed read must not empty the list
        with conn.cursor() as cur:
            cur.execute("UPDATE status_feeds SET components = %s WHERE id = %s",
                        (Json(names), feed_id))
