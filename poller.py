#!/usr/bin/env python3
"""
poller.py
~~~~~~~~~
Skyfarer's poller. Reads the public status feeds of AWS, Azure, Google Cloud,
OVHcloud, DigitalOcean, Hetzner, Linode, Cloudflare, Scaleway, GitHub, Atlassian,
Discord, Render and Netlify (see feeds.py) and sends a notice whenever an entry
touches a region you watch:
Zendesk tickets or ServiceNow incidents, plus Pushover, PagerDuty, Microsoft
Teams, email and SNMP traps (see notifiers.py). When the provider marks the incident
over, the Zendesk ticket gets a comment and moves to "pending" for manual
closure, and the ServiceNow record is resolved.

All incident state is held in Postgres -no local files.

Usage:
    python poller.py              # continuous loop
    python poller.py --once       # single poll then exit
    python poller.py --dry-run    # parse feeds, send nothing
    python poller.py --init-db    # create tables then exit
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

# Before the imports below: each reads its settings when it loads.
load_dotenv()

import db  # noqa: E402
import feeds  # noqa: E402
import notifiers  # noqa: E402
import custom_feeds  # noqa: E402
import providers  # noqa: E402
import retention  # noqa: E402
import settings  # noqa: E402
from feeds import FeedEntry, fmt_dt  # noqa: E402

# Providers whose feed has no stable ID for one event (see _process_grouped).
GROUPED_PROVIDERS = ("AWS", "Azure")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("skyfarer")


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


# ─── Preflight ──────────────────────────────────────────────────────────────

def poll_interval() -> int:
    try:
        return max(30, int(os.getenv("POLL_INTERVAL_SECONDS", "") or 300))
    except ValueError:
        return 300


def preflight(dry_run: bool = False) -> bool:
    """Report what's missing or wrong. Settings are edited in the dashboard,
    so these are warnings: the poller keeps running and picks up the fix."""
    ok = True
    for error in notifiers.config_errors():
        log.error(error); ok = False
    if not dry_run and not notifiers.enabled_channels():
        log.warning("No notification channel is set up: add one in the dashboard, "
                    "under Settings > Channels"); ok = False
    if not any(feeds.watched_regions().values()):
        log.warning("No regions are being watched: add some in the dashboard, "
                    "under Settings > Providers and regions"); ok = False
    return ok


# ─── Incident lifecycle ─────────────────────────────────────────────────────

def _impact(entry: FeedEntry) -> dict | None:
    """The account resources this entry's regions touch, if there's a usable
    account read for its provider."""
    return providers.impact(entry.provider, _regions(entry.region))


def _notice(entry: FeedEntry, *, impact: dict | None = None, **extra) -> dict:
    """What a channel needs to know, as stored in the delivery queue."""
    notice = {
        "provider": entry.provider, "region": entry.region, "title": entry.title,
        "summary": entry.summary, "link": entry.link, "published": entry.published,
        "updated": entry.updated, "noticed": _now_utc(), **extra,
    }
    if impact is None:
        impact = _impact(entry)
    if impact is not None:
        notice["resource_impact"] = impact
        notice["resources_affected"] = impact["total"]
    return notice


def _worth_alerting(entry: FeedEntry) -> bool:
    """Should this incident reach channels that interrupt people? Zendesk
    gets everything regardless. Without this, a first start would page someone
    for every old event still in the feeds, and for next month's maintenance."""
    if entry.is_maintenance and not notifiers.NOTIFY_MAINTENANCE:
        log.info("No alert, scheduled maintenance: %s", entry.title)
        return False
    if entry.published_dt:
        age = datetime.now(timezone.utc) - entry.published_dt
        if age > timedelta(hours=notifiers.NOTIFY_MAX_AGE_HOURS):
            log.info("No alert, published %d days ago: %s", age.days, entry.title)
            return False
    return True


def _notify(conn, incident_id: int, event: str, entry: FeedEntry, dry_run: bool,
            *, alert: bool = True, impact: dict | None = None, **extra) -> None:
    if impact is None:
        impact = _impact(entry)
    if dry_run:
        log.info("[DRY-RUN] Would send %s notices for %s", event, entry.title)
    else:
        if impact is not None:
            db.update_resource_impact(conn, incident_id, impact["regions"], impact["total"])
        notifiers.enqueue(conn, incident_id, event,
                          _notice(entry, impact=impact, **extra), alert=alert)


def _record_new(conn, entry: FeedEntry, dry_run: bool) -> None:
    """First sight of an incident: store it, and queue notices unless it's
    already over."""
    impact = _impact(entry)
    fields = dict(
        guid=entry.guid, provider=entry.provider, region=entry.region,
        title=entry.title, summary=entry.summary, link=entry.link,
        feed_published=entry.published, feed_updated=entry.updated,
        ticket_id=None, detected_at=entry.published_dt,
        is_maintenance=entry.is_maintenance, scheduled_until=entry.scheduled_until,
        resource_counts=impact["regions"] if impact is not None else None,
        resources_affected=impact["total"] if impact is not None else None,
        event_words=(_join(feeds.aws_event_words(entry.title))
                     if entry.provider == "AWS" else None),
    )
    if entry.is_resolved:
        log.info("Skipping already-resolved: %s – %s", entry.provider, entry.title)
        db.insert_incident(conn, state="resolved", resolved_at=entry.updated_dt, **fields)
        return

    log.info("New incident: [%s] %s – %s", entry.provider, entry.region, entry.title)
    incident_id = db.insert_incident(conn, state="open", **fields)
    if incident_id is not None:
        _notify(conn, incident_id, "opened", entry, dry_run,
                alert=_worth_alerting(entry), impact=impact)


def _resolve_incident(conn, rec: dict, entry: FeedEntry, dry_run: bool) -> None:
    """Mark an incident resolved and queue the notices that say so."""
    log.info("Resolved: [%s] %s – %s", entry.provider, entry.region, entry.title)
    db.mark_resolved(conn, rec["guid"], resolved_at=entry.updated_dt)
    _notify(conn, rec["id"], "resolved", entry, dry_run)


def _apply_updates(conn, rec: dict, updates: list[FeedEntry], dry_run: bool) -> None:
    """Attach new entries to their open incident. However many arrived, the
    channels get one notice, about the newest."""
    latest = updates[-1]
    for entry in updates:
        db.add_update(conn, incident_id=rec["id"], guid=entry.guid,
                      title=entry.title, summary=entry.summary,
                      link=entry.link, feed_published=entry.published,
                      published_at=entry.published_dt)
    db.refresh_incident(conn, rec["id"], title=latest.title,
                        summary=latest.summary, link=latest.link,
                        feed_updated=latest.updated,
                        added_updates=len(updates),
                        event_words=(_join(_words(rec).union(
                            *(feeds.aws_event_words(u.title) for u in updates)))
                            if rec["provider"] == "AWS" else None))
    if latest.is_resolved:
        _resolve_incident(conn, rec, latest, dry_run)
    else:
        _notify(conn, rec["id"], "updated", latest, dry_run,
                update_count=len(updates))


def _changed(rec: dict, entry: FeedEntry) -> bool:
    """Has a provider with stable incident IDs said something new? Its entry
    keeps the same ID all through, and the title or the latest update's text
    (the summary) is what moves on."""
    return ((entry.title or "").strip() != (rec.get("title") or "").strip()
            or (entry.summary or "").strip() != (rec.get("summary") or "").strip())


def _update_from_stable(conn, rec: dict, entry: FeedEntry, dry_run: bool) -> None:
    """Record what changed on a stable-ID incident as an update, the way AWS
    and Azure updates are: kept in the incident's history, shown on its row,
    and queued for the channels (tickets always; alerts if NOTIFY_EVENTS asks
    for updates). The update's own ID is the incident's plus a hash of what
    it says, so the same words are never recorded twice."""
    digest = hashlib.sha256(f"{entry.title}\n{entry.summary}".encode()).hexdigest()[:16]
    update = dataclasses.replace(entry, guid=f"{entry.guid}#{digest}")
    log.info("Update: [%s] %s – %s", entry.provider, entry.region, entry.title)
    _apply_updates(conn, rec, [update], dry_run)
    rec.update(title=entry.title, summary=entry.summary)


def _window_moved(rec: dict, entry: FeedEntry) -> bool:
    """Has a planned window's start or end changed since it was stored? An old row has no end yet."""
    start = entry.published_dt
    return ((start is not None and rec.get("detected_at") != start)
            or rec.get("scheduled_until") != entry.scheduled_until)


def _sync_window(conn, rec: dict, entry: FeedEntry) -> None:
    """Keep an open planned window's start and end as the feed gives them now (#52). Rescheduled work
    moves in the calendar; rows stored before the end was known get it on the next poll."""
    if not _window_moved(rec, entry):
        return
    start = entry.published_dt or rec.get("detected_at")
    db.refresh_window(conn, rec["id"], start=start, until=entry.scheduled_until)
    log.info("Window updated: [%s] %s – %s", entry.provider, entry.region, entry.title)


def _regions(region: str) -> set[str]:
    return set(region.split(", "))


def _join(words: set[str]) -> str:
    return " ".join(sorted(words))


def _words(rec: dict) -> set[str]:
    """An open AWS incident's words. Rows from before they were stored only
    have their title."""
    if rec.get("event_words") is not None:
        return set(rec["event_words"].split())
    return feeds.aws_event_words(rec.get("title") or "")


def _matching(provider: str, entry: FeedEntry, live: list[dict]) -> list[dict]:
    """The open incidents an entry belongs to: those sharing a region, and for
    AWS, whose shared feed mixes services, naming the same thing."""
    regions = _regions(entry.region)
    near = [r for r in live if regions & _regions(r["region"])]
    if provider != "AWS":
        return near[:1]
    words = feeds.aws_event_words(entry.title)
    matched = [r for r in near if feeds.aws_same_event(
        words, _words(r), resolving=entry.is_resolved, open_count=len(near))]
    if entry.is_resolved:
        return matched
    # An update naming nothing can't end anything, so with one event open it
    # goes there instead of opening a second ticket.
    if not matched and not words and len(near) == 1:
        return near
    return matched[:1]


def _process_grouped(conn, provider: str, entries: list[FeedEntry],
                     known_guids: set[str], open_incidents: dict[str, dict],
                     dry_run: bool) -> tuple[int, int]:
    """For feeds with no stable event ID. AWS gives every update its own GUID
    and changes the title as an event progresses, and Azure rewords its
    titles, so entries can't be matched on either. Everything from the first
    unresolved entry to the entry that resolves it counts as one incident with
    one ticket, per region: entries sharing a region with an open incident
    belong to it."""
    created = resolved = 0
    live = [r for r in open_incidents.values() if r["provider"] == provider]
    pending: dict[int, tuple[dict, list[FeedEntry]]] = {}

    far_future = datetime.max.replace(tzinfo=timezone.utc)
    new_entries = [e for e in entries if e.guid not in known_guids]
    for entry in sorted(new_entries, key=lambda e: e.published_dt or far_future):
        matched = _matching(provider, entry, live)
        if not matched:
            _record_new(conn, entry, dry_run)
            if not entry.is_resolved:
                created += 1
                live.append(db.get_incident(conn, entry.guid))
            continue
        # One closing post can end several entries of the same event.
        for rec in matched:
            pending.setdefault(rec["id"], (rec, []))[1].append(entry)
            if entry.is_resolved:
                _, updates = pending.pop(rec["id"])
                _apply_updates(conn, rec, updates, dry_run)
                resolved += 1
                live.remove(rec)
            elif provider == "AWS":
                rec["event_words"] = _join(_words(rec) | feeds.aws_event_words(entry.title))
    for rec, updates in pending.values():
        _apply_updates(conn, rec, updates, dry_run)

    return created, resolved


def _ended_entry(rec: dict, page: str, provider_label: str) -> FeedEntry:
    now = datetime.now(timezone.utc)
    return FeedEntry(
        provider=rec["provider"], region=rec["region"], guid=rec["guid"],
        title=rec["title"],
        summary=f"This notice is no longer listed on the {provider_label} status page.",
        link=page, published=fmt_dt(now), updated=fmt_dt(now),
        is_resolved=True, published_dt=now, updated_dt=now,
    )


def _resolve_unlisted_azure(conn, listed: set[str], dry_run: bool,
                            watched: list[str] | None = None) -> int:
    """Azure's feed only lists events in progress, so an open incident whose
    regions have nothing listed any more has ended, whether or not a
    "Mitigated" entry was ever published. An unwatched region isn't in
    `listed` even while its event runs, so for those regions the feed text is
    checked directly: the incident stays open until no entry names them."""
    if watched is None:
        watched = feeds.AZURE_REGIONS
    watched_regions = {r.lower() for r in watched}
    resolved = 0
    for rec in db.get_open_guids(conn).values():
        if rec["provider"] != "Azure" or _regions(rec["region"]) & listed:
            continue
        unwatched = [r for r in _regions(rec["region"])
                     if r.lower() not in watched_regions]
        if ("*" not in watched_regions
                and any(feeds.azure_feed_mentions(r) for r in unwatched)):
            log.info("Keeping open: [%s] %s is unwatched but still in the feed",
                     rec["provider"], rec["region"])
            continue
        _resolve_incident(conn, rec, _ended_entry(rec, feeds.AZURE_STATUS_PAGE, "Azure"),
                          dry_run)
        resolved += 1
    return resolved


def _resolve_unlisted_hetzner(conn, listed: set[str], dry_run: bool) -> int:
    """Hetzner's feed only lists current and upcoming notices, each under a
    stable ID, so an open one that has left the feed is over."""
    resolved = 0
    for rec in db.get_open_guids(conn).values():
        if rec["provider"] != "Hetzner" or rec["guid"] in listed:
            continue
        _resolve_incident(conn, rec, _ended_entry(rec, feeds.HETZNER_STATUS_PAGE, "Hetzner"),
                          dry_run)
        resolved += 1
    return resolved


def _resolve_unlisted_service(conn, provider: str, listed: set[str], page: str,
                              dry_run: bool) -> int:
    """Slack lists only active incidents, so an open one that has left its
    list has ended. Only called after a complete read of that page."""
    resolved = 0
    for rec in db.get_open_guids(conn).values():
        if rec["provider"] != provider or rec["guid"] in listed:
            continue
        _resolve_incident(conn, rec, _ended_entry(rec, page, provider), dry_run)
        resolved += 1
    return resolved


def _resolve_stale_aws(conn, dry_run: bool) -> int:
    """With events kept apart, a closing post worded unlike the rest can miss
    its incident. One with no update for feeds.AWS_STALE is closed, as the
    cloud-status-check skill does."""
    cutoff = datetime.now(timezone.utc) - feeds.AWS_STALE
    resolved = 0
    for rec in db.get_open_guids(conn).values():
        if rec["provider"] != "AWS" or not rec.get("last_seen") or rec["last_seen"] > cutoff:
            continue
        entry = _ended_entry(rec, rec["region"], "AWS")
        entry = dataclasses.replace(
            entry, link=feeds.AWS_STATUS_PAGE,
            summary=f"No update on the AWS status feed for {feeds.AWS_STALE.days} "
                    f"day{'' if feeds.AWS_STALE.days == 1 else 's'}.")
        _resolve_incident(conn, rec, entry, dry_run)
        resolved += 1
    return resolved


def fetch_all(errors: feeds.FeedErrors):
    azure_entries, azure_listed = feeds.fetch_azure_entries(errors)
    hetzner_entries, hetzner_listed = feeds.fetch_hetzner_entries(errors)
    entries = (feeds.fetch_aws_entries(errors) + feeds.fetch_ovh_entries(errors)
               + feeds.fetch_gcp_entries(errors) + azure_entries + hetzner_entries)
    for provider in feeds.statuspage_providers():
        entries += feeds.fetch_statuspage_entries(provider, errors)
    entries += feeds.fetch_datadog_entries(errors)
    service_listed: dict[str, set[str]] = {}
    fetchers = {"Slack": feeds.fetch_slack_entries, "GitLab": feeds.fetch_statusio_entries}
    for provider in feeds.SERVICE_PROVIDERS:
        found, listed = fetchers[provider.name](provider, errors)
        entries += found
        if listed is not None:
            service_listed[provider.name] = listed
    return entries, azure_listed, hetzner_listed, service_listed


def _still_added(conn, entries: list) -> list:
    """An added feed can be renamed, switched off or removed while it is being
    read: file its entries under today's name, or drop them."""
    if not feeds.CUSTOM:
        return entries
    now = {f"feed{f.feed_id}": f for f in custom_feeds.load(conn)}
    read = {f.guid_prefix for f in feeds.CUSTOM}
    out = []
    for entry in entries:
        prefix = entry.guid.split(":", 1)[0]
        if prefix not in read:
            out.append(entry)
        elif prefix in now and now[prefix].regions:
            out.append(dataclasses.replace(entry, provider=now[prefix].name))
    return out


_seeded: list[bool] = []


def _seed_discovery() -> None:
    """Once per process, load the last good account read from Postgres, so a
    provider API that is down when the poller restarts keeps its regions."""
    if _seeded:
        return
    try:
        with db.get_conn() as conn:
            providers.seed(db.provider_resources(conn))
        _seeded.append(True)
    except Exception as exc:  # the poll cycle reports database trouble itself
        log.warning("Couldn't load the last account read: %s", exc)


# Entry IDs from the last poll if every feed was read (see retention.cull).
_last_feed_guids: set[str] | None = None


def poll_once(dry_run: bool = False) -> tuple[int, int]:
    """Run one poll cycle. Returns (incidents_created, incidents_resolved)."""
    errors = feeds.FeedErrors()
    _seed_discovery()
    discovered, api_errors, cleared = providers.discover()
    for name, reason in api_errors.items():
        errors.add(f"{name} API", reason)
    # Account regions are watched alongside the configured ones for this
    # cycle. settings.apply() resets them before the next one.
    feeds.apply_discovered(discovered)
    global _last_feed_guids
    all_entries, azure_listed, hetzner_listed, service_listed = fetch_all(errors)
    # For retention: only a complete read says which incidents are still listed.
    _last_feed_guids = None if errors.errors else {e.guid for e in all_entries}
    parts = {f: custom_feeds.components(f.base_url) for f in feeds.CUSTOM if f.regions}
    created = 0
    resolved = 0
    updated = 0

    try:
        with db.get_conn() as conn:
            db.replace_provider_resources(conn, discovered, cleared, api_errors)
            all_entries = _still_added(conn, all_entries)
            for feed, names in parts.items():
                custom_feeds.save_components(conn, feed.feed_id, names)
            known_guids = db.get_known_guids(conn)
            open_incidents = db.get_open_guids(conn)

            # Everyone but AWS and Azure keeps one ID for an incident's life.
            for entry in all_entries:
                if entry.provider in GROUPED_PROVIDERS:
                    continue
                if entry.guid not in known_guids:
                    _record_new(conn, entry, dry_run)
                    if not entry.is_resolved:
                        created += 1
                elif entry.guid in open_incidents and entry.is_resolved:
                    rec = open_incidents[entry.guid]
                    # Show how it ended, not how it began.
                    db.refresh_incident(conn, rec["id"], title=entry.title,
                                        summary=entry.summary, link=entry.link,
                                        feed_updated=entry.updated, added_updates=0)
                    _resolve_incident(conn, rec, entry, dry_run)
                    resolved += 1
                elif entry.guid in open_incidents and _changed(open_incidents[entry.guid], entry):
                    _update_from_stable(conn, open_incidents[entry.guid], entry, dry_run)
                    updated += 1
                if entry.guid in open_incidents and entry.is_maintenance and not entry.is_resolved:
                    _sync_window(conn, open_incidents[entry.guid], entry)

            for provider in GROUPED_PROVIDERS:
                new, done = _process_grouped(
                    conn, provider,
                    [e for e in all_entries if e.provider == provider],
                    known_guids, open_incidents, dry_run)
                created += new
                resolved += done

            resolved += _resolve_stale_aws(conn, dry_run)
            if azure_listed is not None:
                resolved += _resolve_unlisted_azure(conn, azure_listed, dry_run,
                                                   feeds.AZURE_REGIONS)
            if hetzner_listed is not None:
                resolved += _resolve_unlisted_hetzner(conn, hetzner_listed, dry_run)
            for provider in feeds.SERVICE_PROVIDERS:
                if provider.name in service_listed:
                    resolved += _resolve_unlisted_service(
                        conn, provider.name, service_listed[provider.name],
                        provider.base_url, dry_run)

            db.log_poll(conn, entries_seen=len(all_entries),
                        tickets_created=created, tickets_resolved=resolved,
                        open_count=db.count_open(conn),
                        feed_errors=errors.summary())

    except Exception as exc:
        log.exception("Error during poll cycle")
        try:
            with db.get_conn() as conn:
                db.log_poll(conn, entries_seen=len(all_entries),
                            tickets_created=created, tickets_resolved=resolved,
                            open_count=-1, error=str(exc),
                            feed_errors=errors.summary())
        except Exception:
            pass

    # After the commit above: a cycle that rolled back has queued nothing, so
    # it can't have told anyone about an incident it then forgot. This also
    # retries anything left over from earlier cycles.
    if not dry_run:
        try:
            notifiers.deliver_pending()
        except Exception:
            log.exception("Error delivering notifications")

    open_count = 0
    try:
        with db.get_conn() as conn:
            open_count = db.count_open(conn)
    except Exception:
        pass

    log.info("Cycle complete: %d new, %d updated, %d resolved, %d still open",
             created, updated, resolved, open_count)
    return created, resolved


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="skyfarer", description="Poll cloud status feeds and send notifications")
    parser.add_argument("--once", action="store_true",
                        help="Run a single poll then exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="Parse feeds but send no notifications")
    parser.add_argument("--init-db", action="store_true",
                        help="Create database tables then exit")
    args = parser.parse_args()

    # Also honour env vars -easier when running via compose
    dry_run = args.dry_run or os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes")
    run_once = args.once or os.getenv("RUN_ONCE", "").lower() in ("1", "true", "yes")

    if dry_run:
        log.info("DRY-RUN mode – no notifications will be sent")

    problem = settings.secret_key_problem()
    if problem:
        log.error(problem)
        sys.exit(1)

    db.init_schema()  # idempotent – safe on every start
    if args.init_db:
        log.info("Database ready")
        return
    settings.bootstrap()   # imports .env on the very first start
    settings.apply()
    preflight(dry_run=dry_run)

    if run_once:
        poll_once(dry_run=dry_run)
        return

    watching = {p: r for p, r in feeds.watched_regions().items() if r}
    log.info("Watching: %s", "; ".join(f"{p} ({', '.join(r)})" for p, r in watching.items())
             or "nothing yet")
    log.info("Notification channels: %s", ", ".join(notifiers.enabled_channels()) or "none")
    log.info("Starting continuous poll loop (every %ds)", poll_interval())
    first = True
    culls = retention.Hourly()
    while True:
        try:
            if culls.due():
                retention.run(db.get_conn, feed_guids=_last_feed_guids)  # poll_log, notifications, resolved incidents
            if not first:
                # Changes made in the dashboard since the last poll.
                before = _snapshot()
                settings.apply()
                if _snapshot() != before:
                    log.info("Settings changed in the dashboard")
                    preflight(dry_run=dry_run)
            first = False
            poll_once(dry_run=dry_run)
        except Exception:
            log.exception("Unhandled error during poll cycle")
        time.sleep(poll_interval())


def _snapshot() -> tuple:
    return (tuple(sorted((k, os.getenv(k, "")) for k in settings.MANAGED)),
            tuple(repr(h) for h in notifiers.WEBHOOKS), feeds.CUSTOM)

if __name__ == "__main__":
    main()
