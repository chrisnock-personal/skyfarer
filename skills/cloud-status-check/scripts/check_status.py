#!/usr/bin/env python3
"""Check cloud provider status pages for incidents and maintenance.

Reads the public status feeds of AWS, Azure, Google Cloud, OVHcloud,
DigitalOcean, Linode, Cloudflare, Scaleway and Hetzner, keeps the entries
that name the regions you ask about, and prints what is going on now.

Standard library only, no API keys, read-only GET requests. A one-off check;
for continuous watching with tickets and alerts, run Skyfarer
(https://github.com/chrisnock-personal/skyfarer).

Exit codes: 0 nothing open, 1 something open (incident or maintenance in
progress), 2 usage error, 3 nothing open but at least one feed could not be
read, or a provider named with --provider was skipped (so "nothing open" is
not a clean bill of health).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

USER_AGENT = "cloud-status-check/1.0"
TIMEOUT = 20
SUMMARY_LIMIT = 300

AWS_FEED = "https://status.aws.amazon.com/rss/multipleservices-{region}.rss"
AZURE_FEED = "https://rssfeed.azure.status.microsoft/en-us/status/feed/"
GCP_FEED = "https://status.cloud.google.com/incidents.json"
GCP_PAGE = "https://status.cloud.google.com/"
OVH_FEED = "https://public-cloud.status-ovhcloud.com/history.rss"
HETZNER_FEED = "https://status.hetzner.com/en.atom"
STATUSPAGES = {
    "digitalocean": ("DigitalOcean", "https://status.digitalocean.com"),
    "linode": ("Linode", "https://status.linode.com"),
    "cloudflare": ("Cloudflare", "https://www.cloudflarestatus.com"),
    "scaleway": ("Scaleway", "https://status.scaleway.com"),
}
PROVIDERS = ("aws", "azure", "gcp", "ovh", "digitalocean", "linode",
             "cloudflare", "scaleway", "hetzner")
NAMES = {"aws": "AWS", "azure": "Azure", "gcp": "GCP", "ovh": "OVH",
         "hetzner": "Hetzner", **{k: v[0] for k, v in STATUSPAGES.items()}}

AWS_REGION = re.compile(r"^[a-z]{2}(?:-gov|-iso[a-z]*)?-[a-z]+-\d+$")
AWS_RESOLVED = ("[resolved]", "service is operating normally")
AWS_RESOLVED_PHRASES = (re.compile(
    r"(?<!once )(?<!when )(?<!until )(?<!after )the issue has been resolved"
    r"(?!\s*,?\s*(?:for\s+(?:some|a\s+subset|certain|several|many|most)\b"
    r"|in\s+(?:some|certain)\b"
    r"|(?:but|however|although|though|while|except|partially|only)\b))"),)
AWS_TITLE_PREFIX = re.compile(
    r"^\s*(?:informational message|service is operating normally|update"
    r"|service\s+(?:disruption|impact|degrad(?:ation|ed)|interrupt(?:ion|ed)"
    r"|impairment|issue|event|alert|problem|outage|notice|restor(?:ed|ation)"
    r"|normal))\s*:\s*",
    re.IGNORECASE)
AWS_STATUS_TAG = re.compile(r"\[[^\]]+\]", re.IGNORECASE)
AWS_SERVICE = re.compile(
    r"\b(?:s3|ec2|eks|ecs|rds|aurora|dynamodb|lambda|sqs|sns|kinesis"
    r"|cloudfront|cloudwatch|route\s*53|iam|vpc|api\s*gateway|redshift"
    r"|elasticache|opensearch|elasticsearch|kms|secrets\s*manager"
    r"|step\s*functions|sagemaker|bedrock|athena|glue|emr|efs|fsx"
    r"|workspaces|connect|chime|quicksight|transfer|storage\s*gateway"
    r"|backup|guardduty|security\s*hub|config|cloudtrail|organizations?"
    r"|control\s*tower|outposts|direct\s*connect|global\s*accelerator"
    r"|elb|alb|nlb|autoscaling|elastic\s*beanstalk)\b", re.IGNORECASE)
AWS_STALE = timedelta(days=7)
AZURE_RESOLVED = re.compile(r"^\s*(mitigated|resolved)\b", re.IGNORECASE)
STATUSPAGE_LATEST = re.compile(
    r"</small>\s*(?:<br\s*/?>)?\s*<strong>([^<]+)</strong>", re.IGNORECASE)
DONE = {"resolved", "completed", "postmortem", "finished"}
MAINTENANCE_WORDS = {"scheduled", "planned", "in progress", "in_progress",
                     "verifying", "completed"}
ATOM = "{http://www.w3.org/2005/Atom}"


# ─── Small helpers ──────────────────────────────────────────────────────────

def clean(markup: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html.unescape(markup or ""))
    return re.sub(r"\s+", " ", text).strip()


def short(text: str) -> str:
    return text if len(text) <= SUMMARY_LIMIT else text[:SUMMARY_LIMIT - 1] + "…"


def parse_time(value) -> datetime | None:
    if not value:
        return None
    value = str(value).strip()
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ") if dt else None


def region_pattern(region: str) -> re.Pattern:
    """A region code as a whole word: GRA finds [GRA] and GRA11 but not
    upGRAde. A code ending in a letter also takes a site number (GRA ->
    GRA7, fr-par -> fr-par-1); one ending in a digit is exact (NBG1 is not
    NBG10)."""
    suffix = r"(?:-?\d+)?" if region[-1:].isalpha() else ""
    return re.compile(rf"(?<![A-Z0-9]){re.escape(region)}{suffix}(?![A-Z0-9])",
                      re.IGNORECASE)


def azure_pattern(region: str) -> re.Pattern:
    """An Azure region name exactly: West US is not West US 2, and Central US
    is not South Central US."""
    return re.compile(
        rf"(?<![A-Z0-9])(?<!North )(?<!South )(?<!West )(?<!East )"
        rf"{re.escape(region)}(?![A-Z0-9])(?!\s*\d)", re.IGNORECASE)


def match_regions(regions: list[str], text: str, azure: bool = False) -> list[str]:
    """The asked-for regions named in `text`; ["all"] when none were asked."""
    if not regions:
        return ["all"]
    pattern = azure_pattern if azure else region_pattern
    return [r for r in regions if pattern(r).search(text)]


def item(provider, title, state, regions, link, started=None, updated=None,
         summary="", maintenance=False) -> dict:
    return {"provider": provider, "title": clean(title) or "(no title)",
            "state": state, "maintenance": maintenance, "regions": regions,
            "started": iso(started), "updated": iso(updated),
            "summary": short(clean(summary)), "link": link}


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return response.read()


def rss_items(raw: bytes):
    """Items of an RSS feed. Raises ValueError when the document is not RSS
    with a channel, so a changed feed reads as unreadable, not as all clear."""
    root = ET.fromstring(raw)
    if root.tag != "rss" or root.find("channel") is None:
        raise ValueError("not an RSS feed with a channel")
    for node in root.iter("item"):
        yield {child.tag: (child.text or "") for child in node}


# ─── Parsers: raw feed in, list of items out ────────────────────────────────

def aws_resolves(entry: dict) -> bool:
    title, text = entry.get("title", "").lower(), clean(entry.get("description", "")).lower()
    return (any(m in title for m in AWS_RESOLVED)
            or any(p.search(text) for p in AWS_RESOLVED_PHRASES))


def aws_event_key(title: str) -> str:
    """What an AWS title is about, without the status words around it. AWS
    posts a new entry for every update and rewords the title as an event goes
    on, so status prefixes and tags are ignored when entries are grouped."""
    text = AWS_TITLE_PREFIX.sub("", clean(title))
    text = AWS_STATUS_TAG.sub("", text)
    return re.sub(r"\s+", " ", text).strip().lower() or "(no title)"


def aws_services(title: str) -> set[str]:
    """Named AWS services, for telling different simultaneous events apart."""
    return {re.sub(r"\s+", "", m.group(0).lower())
            for m in AWS_SERVICE.finditer(clean(title))}


def parse_aws(raw: bytes, region: str, since: datetime, now: datetime) -> list[dict]:
    """One RSS feed per region, a new entry for every update. Updates about
    the same service are grouped oldest first into events, each closed by its
    resolving entry, so an early "investigating" post does not stay open once
    the event is over. AWS rewords titles as an event goes on, so a closing
    post with no matching key also ends the open events here, unless it names
    a different service; a resolved S3 post must not close an EC2 event.
    Open events are always shown (unless untouched for AWS_STALE); resolved
    ones only when they ended inside the window."""
    entries = sorted(((parse_time(e.get("pubDate")) or now, e) for e in rss_items(raw)),
                     key=lambda pair: pair[0])
    events, current = [], {}
    for when, entry in entries:
        key = aws_event_key(entry.get("title", ""))
        resolving = aws_resolves(entry)
        attached = False
        if resolving and key not in current:
            named = aws_services(entry.get("title", ""))
            for other_key, group in list(current.items()):
                open_named = set()
                for _, earlier in group:
                    open_named |= aws_services(earlier.get("title", ""))
                if named and open_named and not (named & open_named):
                    continue
                group.append((when, entry))
                events.append((group, "resolved"))
                del current[other_key]
                attached = True
        if not attached:
            group = current.setdefault(key, [])
            group.append((when, entry))
            if resolving:
                events.append((group, "resolved"))
                del current[key]
    events += [(group, "open") for group in current.values()]
    events.sort(key=lambda pair: pair[0][0][0])
    out = []
    for updates, state in events:
        first, (last_when, last) = updates[0][0], updates[-1]
        if state == "resolved" and last_when < since:
            continue
        if state == "open" and now - last_when > AWS_STALE:
            continue
        out.append(item("AWS", last.get("title", ""), state, [region],
                        last.get("link") or "https://health.aws.amazon.com/health/status",
                        started=first, updated=last_when,
                        summary=last.get("description", "")))
    return out


def parse_azure(raw: bytes, regions: list[str]) -> list[dict]:
    """The feed lists only events in progress; "Mitigated - ..." ends one."""
    out = []
    for entry in rss_items(raw):
        title, summary = entry.get("title", ""), entry.get("description", "")
        matched = match_regions(regions, f"{title} {clean(summary)}", azure=True)
        if not matched:
            continue
        state = "resolved" if AZURE_RESOLVED.search(title) else "open"
        out.append(item("Azure", title, state, matched,
                        entry.get("link") or "https://azure.status.microsoft/en-us/status/",
                        updated=parse_time(entry.get("pubDate")), summary=summary))
    return out


def parse_gcp(raw: bytes, regions: list[str], since: datetime) -> list[dict]:
    """Structured incidents with location IDs and an `end` once over. Keeps
    open ones, and those that ended inside the window."""
    wanted = {r.lower() for r in regions}
    incidents = json.loads(raw)
    if not isinstance(incidents, list):
        raise ValueError("GCP incidents feed is not a list")
    out = []
    for incident in incidents:
        end = parse_time(incident.get("end"))
        if end and end < since:
            continue
        locations = sorted({(loc.get("id") or "") for key in (
            "currently_affected_locations", "previously_affected_locations")
            for loc in incident.get(key) or []} - {""})
        if wanted and not locations and not end:
            # Open, but the feed names no location: it may well be ours.
            matched = ["not stated"]
        elif wanted:
            matched = [loc for loc in locations if loc.lower() in wanted]
            if not matched:
                continue
        else:
            matched = locations or ["all"]
        products = ", ".join(p.get("title", "") for p in incident.get("affected_products") or [])
        detail = (incident.get("most_recent_update") or {}).get("text", "")
        out.append(item(
            "GCP", incident.get("external_desc") or incident.get("service_name") or "",
            "resolved" if end else "open", matched, GCP_PAGE + incident.get("uri", ""),
            started=parse_time(incident.get("begin")),
            updated=end or parse_time(incident.get("modified")),
            summary=f"{products}: {detail}" if products else detail))
    return out


def parse_ovh(raw: bytes, regions: list[str], since: datetime,
              upcoming: bool) -> list[dict]:
    """A Statuspage history feed: the newest status label in each entry says
    where it stands. Keeps unfinished entries and those finished recently."""
    out = []
    for entry in rss_items(raw):
        description = entry.get("description", "")
        title = entry.get("title", "")
        matched = match_regions(regions, f"{title} {clean(description)}")
        if not matched:
            continue
        label = STATUSPAGE_LATEST.search(description)
        status = label.group(1).strip().lower() if label else ""
        when = parse_time(entry.get("pubDate"))
        maintenance = ("this is a scheduled event" in description.lower()
                       or "maintenance" in title.lower())
        if status in DONE:
            if not when or when < since:
                continue
            state = "resolved"
        elif maintenance and status == "scheduled":
            if not upcoming:
                continue
            state = "upcoming"
        else:
            state = "open"
        out.append(item("OVH", title, state, matched,
                        entry.get("link") or "https://public-cloud.status-ovhcloud.com",
                        updated=when, summary=clean(description),
                        maintenance=maintenance))
    return out


def parse_statuspage(name: str, base: str, raw: bytes, regions: list[str],
                     key: str, maintenance: bool,
                     now: datetime | None = None) -> list[dict]:
    """Statuspage JSON (incidents/unresolved, scheduled-maintenances/active or
    upcoming). Regions are matched on component names and the title. A
    maintenance still labelled "scheduled" after its start time has passed is
    treated as in progress, not as future work."""
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise ValueError(f"Statuspage response has no {key} list")
    out = []
    for entry in data[key]:
        components = [c.get("name", "") for c in entry.get("components") or []]
        title = entry.get("name") or ""
        matched = match_regions(regions, " | ".join([title, *components]))
        if not matched:
            continue
        status = (entry.get("status") or "").lower()
        updates = entry.get("incident_updates") or []
        latest = clean(updates[0].get("body", "")) if updates else ""
        if maintenance:
            started = parse_time(entry.get("scheduled_for"))
            # Statuspage can leave a maintenance labelled "scheduled" after
            # its start time has passed. It is being carried out now, so it
            # must not read as future work (or as an all clear).
            begun = started is not None and started <= (now or datetime.now(timezone.utc))
            state = "open" if begun or status != "scheduled" else "upcoming"
        else:
            state = "resolved" if status in DONE else "open"
            started = parse_time(entry.get("started_at") or entry.get("created_at"))
        affects = f" (Affects: {', '.join(components)})" if components else ""
        out.append(item(name, title, state, matched,
                        entry.get("shortlink") or f"{base}/incidents/{entry.get('id', '')}",
                        started=started, updated=parse_time(entry.get("updated_at")),
                        summary=f"{status.replace('_', ' ')}: {latest}{affects}",
                        maintenance=maintenance))
    return out


def parse_hetzner(raw: bytes, regions: list[str], upcoming: bool,
                  now: datetime) -> list[dict]:
    """An Atom feed of current and upcoming notices, newest status word first
    in each one's content."""
    out = []
    root = ET.fromstring(raw)
    if root.tag != f"{ATOM}feed":
        raise ValueError("not an Atom feed")
    for entry in root.iter(f"{ATOM}entry"):
        title = entry.findtext(f"{ATOM}title") or ""
        categories = [c.get("term", "") for c in entry.iter(f"{ATOM}category")]
        content = entry.find(f"{ATOM}content")
        paragraphs, words = [], []
        if content is not None and content.get("type") == "html":
            # Escaped HTML: the markup is in the text, not in child elements.
            markup = content.text or ""
            words = [clean(w).lower() for w in re.findall(
                r"<strong[^>]*>(.*?)</strong>", markup, re.IGNORECASE | re.DOTALL)]
            paragraphs = [clean(p) for p in re.findall(
                r"<p[^>]*>(.*?)</p>", markup, re.IGNORECASE | re.DOTALL)] or [clean(markup)]
        elif content is not None:
            for node in content.iter():
                text = " ".join(node.itertext()).strip()
                if node.tag.endswith("}strong") or node.tag == "strong":
                    words.append(text.lower())
                elif node.tag.endswith("}p") or node.tag == "p":
                    paragraphs.append(text)
            if not paragraphs and content.text:
                paragraphs.append(content.text)
        start = next((parse_time(p.split(":", 1)[1]) for p in paragraphs
                      if p.lower().startswith("start:")), None)
        body = " ".join(p for p in paragraphs if not re.match(
            r"(start|estimated end|end):", p, re.IGNORECASE))
        matched = match_regions(regions, " | ".join([title, *categories, body]))
        if not matched:
            continue
        status = next((w for w in words if w != "update"), "")
        maintenance = ("maintenance" in title.lower() or status in MAINTENANCE_WORDS
                       or bool(start and start > now))
        if status in DONE:
            state = "resolved"
        elif start and start > now:
            if not upcoming:
                continue
            state = "upcoming"
        else:
            state = "open"
        link = entry.find(f"{ATOM}link")
        out.append(item("Hetzner", title, state, matched,
                        link.get("href") if link is not None else "https://status.hetzner.com/",
                        started=start, updated=parse_time(entry.findtext(f"{ATOM}updated")),
                        summary=f"{status.replace('_', ' ')}: {body}" if status else body,
                        maintenance=maintenance))
    return out


# ─── Checking one provider ──────────────────────────────────────────────────

def error_text(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, OSError):  # URLError and TimeoutError included
        return type(exc).__name__
    return f"unreadable feed ({type(exc).__name__})"


def check(provider: str, regions: list[str], since: datetime, now: datetime,
          upcoming: bool) -> dict:
    result = {"provider": NAMES[provider], "ok": True, "error": None,
              "note": None, "items": []}
    # (label, url, parser) for each feed. They are read one by one, so a feed
    # that fails does not hide what the others say.
    feeds = []
    if provider == "aws":
        aws_regions = [r.lower() for r in regions if AWS_REGION.match(r.lower())]
        if regions and not aws_regions:
            result["note"] = "skipped: no AWS region code given (e.g. eu-west-2)"
            return result
        if not aws_regions:
            aws_regions = ["us-east-1"]
            result["note"] = "only us-east-1 checked; pass --region for others"
        for region in aws_regions:
            feeds.append((region, AWS_FEED.format(region=region),
                          lambda raw, region=region: parse_aws(raw, region, since, now)))
    elif provider == "azure":
        feeds.append(("", AZURE_FEED, lambda raw: parse_azure(raw, regions)))
    elif provider == "gcp":
        feeds.append(("", GCP_FEED, lambda raw: parse_gcp(raw, regions, since)))
    elif provider == "ovh":
        feeds.append(("", OVH_FEED, lambda raw: parse_ovh(raw, regions, since, upcoming)))
    elif provider == "hetzner":
        feeds.append(("", HETZNER_FEED,
                      lambda raw: parse_hetzner(raw, regions, upcoming, now)))
    else:
        name, base = STATUSPAGES[provider]
        paths = [("incidents", "incidents/unresolved.json", "incidents", False),
                 ("maintenance", "scheduled-maintenances/active.json",
                  "scheduled_maintenances", True)]
        if upcoming:
            paths.append(("upcoming maintenance", "scheduled-maintenances/upcoming.json",
                          "scheduled_maintenances", True))
        for label, path, key, maintenance in paths:
            feeds.append((label, f"{base}/api/v2/{path}",
                          lambda raw, key=key, maintenance=maintenance: parse_statuspage(
                              name, base, raw, regions, key, maintenance, now=now)))
    errors = []
    for label, url, parse in feeds:
        try:
            result["items"] += parse(fetch(url))
        except Exception as exc:  # any failure is "unknown", never a crash or all clear
            errors.append((label, error_text(exc)))
    if errors:
        reasons = {text for _, text in errors}
        if len(errors) == len(feeds) and len(reasons) == 1:
            error = reasons.pop()  # nothing could be read, all for one reason
        else:
            error = "; ".join(f"{label}: {text}" for label, text in errors)
        result.update(ok=False, error=error)
    return result


# ─── Output ─────────────────────────────────────────────────────────────────

ORDER = {"open": 0, "upcoming": 1, "resolved": 2}


def render(results: list[dict], regions: list[str], hours: int, now: datetime) -> str:
    lines = [f"Checked {iso(now)} · regions: {', '.join(regions) or 'all'} · "
             f"window: last {hours} h"]
    for result in results:
        name = result["provider"]
        if not result["ok"]:
            lines.append(f"{name}: COULD NOT READ ({result['error']}), status unknown")
            if not result["items"]:
                continue
        items = sorted(result["items"], key=lambda i: ORDER[i["state"]])
        note = f" ({result['note']})" if result["note"] else ""
        if not items and (result["note"] or "").startswith("skipped"):
            lines.append(f"{name}: {result['note']}")
            continue
        if not items:
            lines.append(f"{name}: nothing reported{note}")
            continue
        lines.append(f"{name}:{note}" if result["ok"] else f"{name}, from what could be read:")
        for i in items:
            kind = "MAINTENANCE " if i["maintenance"] else ""
            start_word = "starts" if i["state"] == "upcoming" else "started"
            times = ", ".join(f"{word} {i[k]}" for k, word in (
                ("started", start_word), ("updated", "updated")) if i[k])
            lines.append(f"  [{kind}{i['state'].upper()}] {i['title']}")
            lines.append(f"      regions: {', '.join(i['regions'])}"
                         + (f" · {times}" if times else ""))
            if i["summary"]:
                lines.append(f"      {i['summary']}")
            lines.append(f"      {i['link']}")
    open_items = [i for r in results for i in r["items"] if i["state"] == "open"]
    incidents = sum(not i["maintenance"] for i in open_items)
    failed = [r["provider"] for r in results if not r["ok"]]
    summary = (f"Summary: {incidents} incident(s) open, "
               f"{len(open_items) - incidents} maintenance in progress")
    if failed:
        summary += f"; could not read {', '.join(failed)}"
    lines.append(summary)
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Check cloud provider status pages for incidents in given regions.")
    parser.add_argument("--provider", nargs="+", choices=PROVIDERS, metavar="NAME",
                        help=f"providers to check (default: all): {', '.join(PROVIDERS)}")
    parser.add_argument("--region", nargs="+", default=[], metavar="CODE",
                        help="region codes or names to match, e.g. eu-west-2 'UK South' "
                             "europe-west2 GRA LON1 FSN1 (default: every region)")
    parser.add_argument("--hours", type=int, default=24,
                        help="also show events resolved within this many hours (default 24); "
                             "open events are always shown")
    parser.add_argument("--upcoming", action="store_true",
                        help="include planned maintenance that has not started yet")
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)
    if args.hours < 0:
        parser.error("--hours must be 0 or more")

    providers = args.provider or list(PROVIDERS)
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=args.hours)
    with ThreadPoolExecutor(max_workers=len(providers)) as pool:
        results = list(pool.map(
            lambda p: check(p, args.region, since, now, args.upcoming), providers))

    if args.json:
        print(json.dumps({"checked_at": iso(now), "regions": args.region,
                          "window_hours": args.hours, "providers": results}, indent=2))
    else:
        print(render(results, args.region, args.hours, now))

    if any(i["state"] == "open" for r in results for i in r["items"]):
        return 1
    # A provider asked for by name but skipped was not checked, so not a 0.
    skipped = args.provider and any((r["note"] or "").startswith("skipped") for r in results)
    return 3 if skipped or any(not r["ok"] for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
