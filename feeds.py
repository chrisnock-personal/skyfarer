"""
feeds.py
~~~~~~~~
Reads each provider's public status feed and turns the entries that touch a
watched region into FeedEntry records. Nothing here writes to the database or
sends anything: poller.py decides what an entry means for an incident.

Providers
---------
AWS            one RSS feed per region; every update is a new entry
OVH            Statuspage RSS, filtered by region code in the text
Azure          RSS listing only events in progress
GCP            incidents.json, structured, with location IDs
DigitalOcean,  Statuspage JSON API (incidents + scheduled maintenance),
Linode,        matched on the incident's components and title
Cloudflare,
Scaleway
Hetzner        Atom feed listing only current and upcoming notices
Slack          current-status JSON, active incidents only, by service name
GitLab         Status.io JSON, by component name
Datadog        history RSS of the site picked on the Providers page; incidents only
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urljoin, urlsplit

import feedparser
import requests

log = logging.getLogger("skyfarer.feeds")


def _env_list(name: str) -> list[str]:
    return [v.strip() for v in os.getenv(name, "").split(",") if v.strip()]


# ─── Configuration ──────────────────────────────────────────────────────────

AWS_STALE_DAYS_DEFAULT = 7
AWS_STALE_DAYS_MAX = 3650


def parse_days(value: str) -> Optional[int]:
    """A positive whole number of days, or None."""
    text = str(value).strip()
    if not (text.isascii() and text.isdigit()) or not 1 <= int(text) <= AWS_STALE_DAYS_MAX:
        return None
    return int(text)


def configure() -> None:
    """Read the settings from the environment. settings.apply() puts the
    database's values there and calls this before every poll, so a change made
    in the dashboard applies from the next one. Regions discovered from an
    account API are added again by the poller after this runs."""
    global AWS_STALE, AWS_REGIONS, OVH_REGIONS, AZURE_REGIONS, GCP_REGIONS, HETZNER_REGIONS
    global FILTER_KEYWORDS, OVH_FEED_URL, AZURE_FEED_URL, GCP_INCIDENTS_URL, HETZNER_FEED_URL
    global DISCOVERED_REGIONS, DATADOG_REGIONS
    DISCOVERED_REGIONS = {}
    DATADOG_REGIONS = _env_list("DATADOG_REGIONS")
    AWS_REGIONS = _env_list("AWS_REGIONS")
    OVH_REGIONS = _env_list("OVH_REGIONS")
    AZURE_REGIONS = _env_list("AZURE_REGIONS")
    GCP_REGIONS = _env_list("GCP_REGIONS")
    HETZNER_REGIONS = _env_list("HETZNER_REGIONS")
    FILTER_KEYWORDS = _env_list("FILTER_KEYWORDS")
    AWS_STALE = timedelta(days=parse_days(os.getenv("AWS_STALE_DAYS", "")) or AWS_STALE_DAYS_DEFAULT)

    # Feed addresses stay in .env: they only change for testing.
    OVH_FEED_URL = os.getenv("OVH_FEED_URL", "https://public-cloud.status-ovhcloud.com/history.rss")
    AZURE_FEED_URL = os.getenv("AZURE_FEED_URL", "https://rssfeed.azure.status.microsoft/en-us/status/feed/")
    GCP_INCIDENTS_URL = os.getenv("GCP_INCIDENTS_URL", "https://status.cloud.google.com/incidents.json")
    HETZNER_FEED_URL = os.getenv("HETZNER_FEED_URL", "https://status.hetzner.com/en.atom")


# Regions found from a provider's account API, keyed by provider. They are
# merged with the configured ones for this process only: the poller refreshes
# them each cycle, and a dashboard process reads the last good snapshot from
# Postgres instead of making its own API calls.
DISCOVERED_REGIONS: dict[str, list[str]] = {}


def _union_regions(*groups) -> list[str]:
    """Combine region lists without repeating a code in a different case."""
    out: list[str] = []
    for group in groups:
        for region in group or []:
            region = region.strip()
            if region and region not in out:
                out.append(region)
    return [r for i, r in enumerate(out)
            if r.lower() not in {x.lower() for x in out[:i]}]


def apply_discovered(discovered: dict[str, dict]) -> None:
    """Watch the regions found in a user's account as well as the configured
    ones. Keys are provider names; values are region -> resource count. Rebuild
    from the environment each time, so a removed key can't leave regions behind
    until the next settings.apply()."""
    global AWS_REGIONS, HETZNER_REGIONS, DISCOVERED_REGIONS
    DISCOVERED_REGIONS = {name: list(regions) for name, regions in discovered.items()}
    AWS_REGIONS = _union_regions(_env_list("AWS_REGIONS"), DISCOVERED_REGIONS.get("AWS", []))
    HETZNER_REGIONS = _union_regions(_env_list("HETZNER_REGIONS"),
                                    DISCOVERED_REGIONS.get("Hetzner", []))


configure()

AWS_STATUS_PAGE = "https://health.aws.amazon.com/health/status"
AWS_FEED_TEMPLATE = "https://status.aws.amazon.com/rss/multipleservices-{region}.rss"
AZURE_STATUS_PAGE = "https://azure.status.microsoft/en-us/status/"
GCP_STATUS_PAGE = "https://status.cloud.google.com/"
HETZNER_STATUS_PAGE = "https://status.hetzner.com/"
SUMMARY_LIMIT = 4000


@dataclass(frozen=True)
class StatuspageProvider:
    """A provider whose status page runs on Atlassian Statuspage, read through
    its public JSON API rather than the RSS feed: the API names the affected
    components (which is where these providers put the region) and gives each
    incident a stable ID and a machine-readable status."""
    name: str
    env: str          # prefix of its settings: <env>_REGIONS, <env>_STATUS_URL
    default_url: str

    @property
    def regions(self) -> list[str]:
        return _union_regions(_env_list(f"{self.env}_REGIONS"),
                              DISCOVERED_REGIONS.get(self.name, []))

    @property
    def base_url(self) -> str:
        return os.getenv(f"{self.env}_STATUS_URL", self.default_url).rstrip("/")

    @property
    def guid_prefix(self) -> str:
        return self.name.lower()

    def get_json(self, url: str, errors: FeedErrors):
        return _get_json(self.name, url, errors)

    def match(self, components: list[str], title: str) -> list[str]:
        return _match_regions(self.regions, " | ".join([title, *components]))


@dataclass(frozen=True)
class CustomFeed(StatuspageProvider):
    """A status page an admin added by address (see custom_feeds.py). Its
    components are picked from the feed's own list, so they match exactly."""
    feed_id: int = 0
    enabled: bool = True
    selected: tuple = ("*",)

    @property
    def regions(self) -> list[str]:
        return list(self.selected) if self.enabled else []

    @property
    def base_url(self) -> str:
        return self.default_url

    @property
    def guid_prefix(self) -> str:
        return f"feed{self.feed_id}"

    def get_json(self, url: str, errors: FeedErrors):
        try:
            return fetch_https_json(url)
        except FeedProblem as exc:
            errors.add(self.name, str(exc).rstrip("."))
        return None

    def match(self, components: list[str], title: str) -> list[str]:
        if "*" in self.regions:
            return ["all"]
        return [r for r in self.regions
                if r in components or region_pattern(r).search(title)]


class FeedProblem(Exception):
    """Why an added feed couldn't be read, in words."""


FEED_BYTES_LIMIT = 5 * 1024 * 1024


def fetch_https_json(url: str):
    """GET JSON from an address somebody typed: https only, including after a
    redirect, and no more than FEED_BYTES_LIMIT."""
    try:
        for _ in range(4):
            if urlsplit(url).scheme != "https":
                raise FeedProblem("The address redirects away from https.")
            with requests.get(url, timeout=10, headers={"User-Agent": "skyfarer"},
                              allow_redirects=False, stream=True) as resp:
                if resp.is_redirect:
                    url = urljoin(url, resp.headers["Location"])
                    continue
                if resp.status_code != 200:
                    raise FeedProblem(f"No feed at this address (HTTP {resp.status_code}).")
                body = b""
                for chunk in resp.iter_content(65536):
                    body += chunk
                    if len(body) > FEED_BYTES_LIMIT:
                        raise FeedProblem("The feed is too large to read.")
            return json.loads(body)
        raise FeedProblem("The address redirects too many times.")
    except requests.RequestException as exc:
        raise FeedProblem(f"No feed at this address ({type(exc).__name__}).") from None
    except ValueError:
        raise FeedProblem("That address answers, but not with a status feed.") from None


STATUSPAGE_PROVIDERS = (
    StatuspageProvider("DigitalOcean", "DIGITALOCEAN", "https://status.digitalocean.com"),
    StatuspageProvider("Linode", "LINODE", "https://status.linode.com"),
    StatuspageProvider("Cloudflare", "CLOUDFLARE", "https://www.cloudflarestatus.com"),
    StatuspageProvider("Scaleway", "SCALEWAY", "https://status.scaleway.com"),
    StatuspageProvider("GitHub", "GITHUB", "https://www.githubstatus.com"),
    StatuspageProvider("Atlassian", "ATLASSIAN", "https://status.atlassian.com"),
    StatuspageProvider("Discord", "DISCORD", "https://discordstatus.com"),
    StatuspageProvider("Render", "RENDER", "https://status.render.com"),
    StatuspageProvider("Netlify", "NETLIFY", "https://www.netlifystatus.com"),
)


SLACK_STATUS_PAGE = "https://slack-status.com"
SLACK_CURRENT_URL = "https://slack-status.com/api/v2.0.0/current"
GITLAB_STATUS_PAGE = "https://status.gitlab.com"
# Status.io page ID for GitLab; the same reader works for other Status.io pages.
GITLAB_STATUS_URL = "https://api.status.io/1.0/status/5b36dc6502d06804c08349f7"
# Status.io codes (kb.status.io "API Status Codes"). Incident state: 400 is resolved.
STATUSIO_STATE = {100: "Investigating", 200: "Identified", 300: "Monitoring", 400: "Resolved"}
STATUSIO_RESOLVED = 400
# Per-message impact: the status of the affected components.
STATUSIO_IMPACT = {100: "Operational", 200: "Maintenance", 300: "Degraded performance",
                   400: "Partial service disruption", 500: "Service disruption", 600: "Security event"}

SERVICE_PROVIDERS = (
    StatuspageProvider("Slack", "SLACK", SLACK_STATUS_PAGE),
    StatuspageProvider("GitLab", "GITLAB", GITLAB_STATUS_PAGE),
)


# The feeds an admin added, as settings.apply() last read them.
CUSTOM: tuple = ()


def set_custom(found) -> None:
    global CUSTOM
    CUSTOM = tuple(found)


def statuspage_providers() -> tuple:
    return (*STATUSPAGE_PROVIDERS, *CUSTOM)


def provider_names() -> tuple:
    """Every provider, built in and added, in display order."""
    return (*PROVIDER_NAMES, *(f.name for f in CUSTOM))


def watched_regions(discovered: Optional[dict[str, dict]] = None) -> dict[str, list[str]]:
    """Every provider and the regions watched on it, in display order. A
    provider with no regions is switched off. `discovered` lets a process that
    doesn't poll show the last account snapshot kept in Postgres."""
    regions = {
        "AWS": AWS_REGIONS, "Azure": AZURE_REGIONS, "GCP": GCP_REGIONS,
        "OVH": OVH_REGIONS,
    }
    for p in STATUSPAGE_PROVIDERS:
        regions[p.name] = p.regions
    regions["Hetzner"] = HETZNER_REGIONS
    for p in SERVICE_PROVIDERS:
        regions[p.name] = p.regions
    regions["Datadog"] = DATADOG_REGIONS
    for p in CUSTOM:
        regions[p.name] = p.regions
    extra = DISCOVERED_REGIONS if discovered is None else discovered
    for name, counts in extra.items():
        if name in regions:
            regions[name] = _union_regions(regions[name], counts)
    return regions


PROVIDER_NAMES = tuple(watched_regions())

# ─── Status markers ─────────────────────────────────────────────────────────

# OVH's feed is a Statuspage feed: each entry's description lists its updates,
# newest first, each one labelled with a status word. Only the newest label
# says where the incident stands now.
STATUSPAGE_LATEST_STATUS = re.compile(
    r"</small>\s*(?:<br\s*/?>)?\s*<strong>([^<]+)</strong>", re.IGNORECASE)
STATUSPAGE_DONE = {"resolved", "completed", "postmortem"}

# AWS marks the end of an event in the title ("Informational message:
# [RESOLVED] ...", "Service is operating normally: [RESOLVED] ...").
RESOLVED_TITLE_MARKERS = ("[resolved]", "service is operating normally")
RESOLVED_PHRASES = (re.compile(
    r"(?<!once )(?<!when )(?<!until )(?<!after )the issue has been resolved"
    r"(?!\s*,?\s*(?:for\s+(?:some|a\s+subset|certain|several|many|most)\b"
    r"|in\s+(?:some|certain)\b"
    r"|(?:but|however|although|though|while|except|partially|only)\b))"),)

# AWS gives no event ID, so updates are told apart by the words in their titles.
# The same rules as skills/cloud-status-check (a test keeps the two alike).
AWS_TITLE_PREFIX = re.compile(
    r"^\s*(?:informational message|service is operating normally|update"
    r"|service\s+(?:disruption|impact|degrad(?:ation|ed)|interrupt(?:ion|ed)"
    r"|impairment|issue|event|alert|problem|outage|notice|restor(?:ed|ation)"
    r"|normal))\s*:\s*",
    re.IGNORECASE)
AWS_STATUS_TAG = re.compile(r"\[[^\]]+\]", re.IGNORECASE)
# Status wording changes; the words that name what is affected are more
# stable. AWS keeps adding services, so this is a stop list, not a service
# list: anything left over is treated as distinctive, even if we've not seen
# it before.
AWS_GENERIC_WORDS = frozenset("""
    a access amazon an and api are as at aws be been by connectivity customer
    customers did do does again is degradation degraded delay delays
    disruption elevated error
    errors event events experiencing failure failures for from has have high
    impact incident incidents increased increase increasing
    informational intermittent issue issues it its latency latencies
    maintenance message monitoring normal normally notice of on once operating
    operational or our outage outages partial partially performance problem problems rate
    rates resolution resolved restored service services slow some status the
    their this timeouts to unavailable update updates users was were will with
""".split())
# Where an event is does not say what it is: two services in one region share
# all of these words.
AWS_PLACE_WORDS = frozenset("""
    in region regions availability zone zones az azs single multiple global
    us eu ap sa ca me af il mx cn gov east west north south central northeast
    southeast northwest southwest n virginia ohio california oregon canada
    calgary mexico sao paulo ireland london paris frankfurt stockholm milan
    spain zurich tel aviv israel bahrain uae cape town africa europe asia
    pacific middle mumbai hyderabad singapore sydney melbourne jakarta
    malaysia thailand taipei hong kong tokyo osaka seoul
""".split())
AWS_ZONE_ID = re.compile(r"\b[a-z]{3,4}\d-az\d+\b", re.IGNORECASE)
# Names that a dropped or shared word would make look like another service
# ("api" is generic; Amazon Connect is not Direct Connect).
AWS_JOINED_NAMES = ((re.compile(r"\bapi\s+gateway\b", re.IGNORECASE), "apigateway"),
                    (re.compile(r"\bdirect\s+connect\b", re.IGNORECASE), "directconnect"))
def aws_event_words(title: str) -> set[str]:
    """The distinctive words of a title: status wording, prefixes and places
    removed.
    The generic words barely change; AWS's services do, so anything left is
    meaningful even if we have not seen that service before."""
    text = AWS_TITLE_PREFIX.sub("", _clean(title))
    text = AWS_ZONE_ID.sub("", AWS_STATUS_TAG.sub("", text))
    for pattern, joined in AWS_JOINED_NAMES:
        text = pattern.sub(joined, text)
    return {word for word in re.findall(r"[a-z0-9]+", text.lower())
            if word not in AWS_GENERIC_WORDS and word not in AWS_PLACE_WORDS
            and not word.isdigit()}


def aws_same_event(words: set[str], group_words: set[str], *, resolving: bool,
                   open_count: int) -> bool:
    """Whether an update belongs to an open event. Both named: only if one
    name contains the other, since services share single words (Elastic Load
    Balancing, Elastic Container Service). Neither named: the same event. Only one named: a plain
    closing post may end it only when it is the sole open event. Otherwise
    stay open, because a stale OPEN is cheaper than a wrong all clear."""
    if words and group_words:
        return words <= group_words or group_words <= words
    if not words and not group_words:
        return True
    return bool(resolving and not words and open_count == 1)


# Azure's end state is a title prefix ("Mitigated - ..."). The feed only lists
# events in progress, so an entry can also just disappear when one ends.
AZURE_RESOLVED_TITLE = re.compile(r"^\s*(mitigated|resolved)\b", re.IGNORECASE)

# How a Statuspage RSS entry marks planned work rather than a fault.
SCHEDULED_MARKER = "this is a scheduled event"

# Hetzner labels each update with a status word (<strong>In_progress</strong>,
# <strong>Update</strong>, ...), newest first. Maintenance moves through
# planned -> in progress -> completed; incidents through investigating ->
# identified -> monitoring -> resolved.
HETZNER_STATUS = re.compile(r"<strong>\s*([^<]+?)\s*</strong>", re.IGNORECASE)
HETZNER_DONE = {"resolved", "completed", "finished"}
HETZNER_MAINTENANCE_WORDS = {"planned", "scheduled", "in_progress", "in progress", "completed"}
HETZNER_START = re.compile(r"<p>\s*Start:\s*([0-9T:+\-]+)\s*</p>")
# The notice's own schedule lines, which the summary leaves out: the dates are
# already in the incident's start and update times.
HETZNER_SCHEDULE = re.compile(r"<p>\s*(?:Start|Estimated end|End):[^<]*</p>", re.IGNORECASE)


# ─── Data model ─────────────────────────────────────────────────────────────

@dataclass
class FeedEntry:
    """Represents a single entry from a provider's status feed."""
    provider: str
    region: str
    guid: str
    title: str
    summary: str
    link: str
    published: str
    updated: str
    is_resolved: bool
    published_dt: Optional[datetime]
    updated_dt: Optional[datetime]
    is_maintenance: bool = False
    scheduled_until: Optional[datetime] = None


class FeedErrors:
    """Feeds that couldn't be read this cycle, for poll_log and the dashboard.
    A provider with an unreadable feed still has its incidents left as they
    were: only a good read can close anything."""

    def __init__(self) -> None:
        self.errors: dict[str, str] = {}

    def add(self, provider: str, message: str) -> None:
        log.error("%s feed: %s", provider, message)
        self.errors.setdefault(provider, message)

    def summary(self) -> Optional[str]:
        if not self.errors:
            return None
        return "; ".join(f"{p}: {m}" for p, m in self.errors.items())


# ─── Helpers ────────────────────────────────────────────────────────────────

def _clean(markup: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", markup or ""))
    return re.sub(r"\s+", " ", text).strip()


def _pub_date(entry) -> str:
    if hasattr(entry, "published_parsed") and entry.published_parsed:
        return time.strftime("%Y-%m-%d %H:%M UTC", entry.published_parsed)
    return entry.get("published", entry.get("updated", "unknown"))


def _updated_date(entry) -> str:
    if hasattr(entry, "updated_parsed") and entry.updated_parsed:
        return time.strftime("%Y-%m-%d %H:%M UTC", entry.updated_parsed)
    if entry.get("updated"):
        return entry["updated"]
    return _pub_date(entry)


def _pub_dt(entry) -> Optional[datetime]:
    """The feed's own published time, as a real datetime (UTC) -None if unparseable."""
    if hasattr(entry, "published_parsed") and entry.published_parsed:
        return datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
    return None


def _updated_dt(entry) -> Optional[datetime]:
    """The feed's own updated time, as a real datetime (UTC) -falls back to published."""
    if hasattr(entry, "updated_parsed") and entry.updated_parsed:
        return datetime(*entry.updated_parsed[:6], tzinfo=timezone.utc)
    return _pub_dt(entry)


def iso_dt(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO 8601 timestamp to UTC -None if missing or unparseable."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (AttributeError, TypeError, ValueError):
        return None


def fmt_dt(value: Optional[datetime]) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if value else "unknown"


def region_pattern(region: str) -> re.Pattern:
    """Match a region code as a whole word, so GRA finds [GRA] and GRA11 but
    not upGRAde or miGRAted. A code ending in a letter also takes a site
    number (GRA -> GRA7, fr-par -> fr-par-1); one ending in a digit is exact
    (GRA7 is not GRA71, NBG1 is not NBG10)."""
    suffix = r"(?:-?\d+)?" if region[-1:].isalpha() else ""
    return re.compile(rf"(?<![A-Z0-9]){re.escape(region)}{suffix}(?![A-Z0-9])",
                      re.IGNORECASE)


def azure_region_pattern(region: str) -> re.Pattern:
    """Match an Azure region name exactly: West US is not West US 2, and
    Central US is not South Central US."""
    return re.compile(
        rf"(?<![A-Z0-9])(?<!North )(?<!South )(?<!West )(?<!East )"
        rf"{re.escape(region)}(?![A-Z0-9])(?!\s*\d)",
        re.IGNORECASE)


def _match_regions(regions: list[str], text: str) -> list[str]:
    """The watched regions named in `text`. `*` watches everything."""
    if "*" in regions:
        return ["all"]
    return [r for r in regions if region_pattern(r).search(text)]


def matches_filter(entry) -> bool:
    """True if the entry should be ingested. With no FILTER_KEYWORDS
    configured, everything passes -this is an opt-in narrowing filter."""
    if not FILTER_KEYWORDS:
        return True
    blob = f"{entry.get('title', '')} {entry.get('summary', entry.get('description', ''))}".upper()
    return any(kw.upper() in blob for kw in FILTER_KEYWORDS)


def safe_link(raw_link: str, fallback: str) -> str:
    """Only ever store an http(s) link -this value ends up rendered into an
    <a href> on the dashboard, and feed content is untrusted input."""
    scheme = urlsplit(raw_link or "").scheme.lower()
    if scheme in ("http", "https"):
        return raw_link
    return fallback


def _parse(provider: str, url: str, errors: FeedErrors):
    """feedparser never raises on a network error; it hands back an empty
    feed. Returns None (and records why) unless the feed was really read."""
    try:
        feed = feedparser.parse(url)
    except Exception as exc:
        errors.add(provider, type(exc).__name__)
        return None
    status = getattr(feed, "status", None)
    if status is None or status >= 400:
        reason = getattr(feed, "bozo_exception", None)
        errors.add(provider, f"HTTP {status}" if status else
                   (type(reason).__name__ if reason else "no response"))
        return None
    return feed


def _is_resolved(entry) -> bool:
    """True if an RSS entry says the incident is over.

    Checks the provider's own status markers, not every word of the text:
    prose such as "power has not yet been restored" or "the console is
    operational, though customers..." is an update on a live incident.
    """
    match = STATUSPAGE_LATEST_STATUS.search(entry.get("summary", ""))
    if match:
        return match.group(1).strip().lower() in STATUSPAGE_DONE
    title = entry.get("title", "").lower()
    text = _clean(entry.get("summary", entry.get("description", ""))).lower()
    return (any(marker in title for marker in RESOLVED_TITLE_MARKERS)
            or any(phrase.search(text) for phrase in RESOLVED_PHRASES))


# ─── AWS, OVH, Azure, Google Cloud ──────────────────────────────────────────

def fetch_aws_entries(errors: FeedErrors) -> list[FeedEntry]:
    entries: list[FeedEntry] = []
    for region in AWS_REGIONS:
        url = AWS_FEED_TEMPLATE.format(region=region)
        log.info("Polling AWS  %s", url)
        feed = _parse("AWS", url, errors)
        if feed is None:
            continue
        for entry in feed.entries:
            if not matches_filter(entry):
                continue
            guid = entry.get("id") or entry.get("link") or entry.get("title", "")
            entries.append(FeedEntry(
                provider="AWS", region=region, guid=guid,
                title=entry.get("title", "(no title)"),
                summary=_clean(entry.get("summary", entry.get("description", ""))),
                link=safe_link(entry.get("link", url), url),
                published=_pub_date(entry),
                updated=_updated_date(entry),
                is_resolved=_is_resolved(entry),
                published_dt=_pub_dt(entry),
                updated_dt=_updated_dt(entry),
            ))
    return entries


# OVH scheduled notices give the window in two places (checked against the public feed, 2026-12-28):
#   "<b>End time :</b> 11/02/2027 17:00 UTC" (dd/mm/yyyy), and a header such as
#   "Feb 9, 2027, 09:00 UTC - Feb 11, 2027, 17:00 UTC" (same-day: "Jan 13, 2027, 09:30 UTC - 11:00 UTC").
OVH_END_LINE = re.compile(r"End time\s*:\s*(?:</b>)?\s*(\d{2})/(\d{2})/(\d{4})\s+(\d{2}):(\d{2})\s*UTC", re.IGNORECASE)
OVH_HEADER = re.compile(
    r"([A-Za-z]{3})\s+(\d{1,2}),\s*(\d{4}),\s*(\d{1,2}):(\d{2})\s*(?:UTC)?\s*-\s*"
    r"(?:([A-Za-z]{3})\s+(\d{1,2}),\s*(\d{4}),\s*)?(\d{1,2}):(\d{2})\s*UTC")


def ovh_window_end(raw: str) -> Optional[datetime]:
    """When an OVH scheduled notice ends (UTC), from its raw HTML; None when the notice does not say.
    The start is the entry's pubDate, which for a scheduled event is the window start."""
    text = (raw or "").replace("&nbsp;", " ")
    match = OVH_END_LINE.search(text)
    if match:
        day, month, year, hour, minute = (int(g) for g in match.groups())
        return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
    flat = re.sub(r"<[^>]+>", "", text)
    match = OVH_HEADER.search(flat)
    if not match:
        return None
    m1, d1, y1, _h1, _n1, m2, d2, y2, h2, n2 = match.groups()
    if m2 is None:  # same-day form: the end shares the start's date
        m2, d2, y2 = m1, d1, y1
    try:
        end_month = datetime.strptime(m2.title(), "%b").month
        return datetime(int(y2), end_month, int(d2), int(h2), int(n2), tzinfo=timezone.utc)
    except ValueError:
        return None


def fetch_ovh_entries(errors: FeedErrors) -> list[FeedEntry]:
    entries: list[FeedEntry] = []
    if not OVH_REGIONS:
        return entries
    log.info("Polling OVH  %s", OVH_FEED_URL)
    feed = _parse("OVH", OVH_FEED_URL, errors)
    if feed is None:
        return entries
    for entry in feed.entries:
        guid = entry.get("id") or entry.get("link") or entry.get("title", "")
        text = f"{entry.get('title', '')} {_clean(entry.get('summary', entry.get('description', '')))}"
        matched = _match_regions(OVH_REGIONS, text)
        if not matched or not matches_filter(entry):
            continue
        entries.append(FeedEntry(
            provider="OVH", region=", ".join(matched), guid=guid,
            title=entry.get("title", "(no title)"),
            summary=_clean(entry.get("summary", entry.get("description", ""))),
            link=safe_link(entry.get("link", OVH_FEED_URL), OVH_FEED_URL),
            published=_pub_date(entry),
            updated=_updated_date(entry),
            is_resolved=_is_resolved(entry),
            published_dt=_pub_dt(entry),
            updated_dt=_updated_dt(entry),
            is_maintenance=SCHEDULED_MARKER in entry.get("summary", "").lower(),
            scheduled_until=(ovh_window_end(entry.get("summary", entry.get("description", "")))
                             if SCHEDULED_MARKER in entry.get("summary", "").lower() else None),
        ))
    return entries


# Every entry's text from the last successful Azure read, watched region or
# not, so an incident in a region that has since been unwatched can still be
# closed once its event has really left the feed (azure_feed_mentions()).
AZURE_FEED_TEXTS: list[str] = []


def azure_feed_mentions(region: str) -> bool:
    """Whether the last Azure feed read has any entry naming `region`."""
    pattern = azure_region_pattern(region)
    return any(pattern.search(text) for text in AZURE_FEED_TEXTS)


def fetch_azure_entries(errors: FeedErrors) -> tuple[list[FeedEntry], Optional[set[str]]]:
    """Returns the entries to process, and every region the feed currently
    lists an event for. The second value is None unless the feed was
    definitely read, because an empty result then means "nothing is wrong"
    and open incidents get closed on the strength of it."""
    entries: list[FeedEntry] = []
    if not AZURE_REGIONS:
        return entries, None
    log.info("Polling Azure  %s", AZURE_FEED_URL)
    feed = _parse("Azure", AZURE_FEED_URL, errors)
    if feed is None:
        return entries, None
    if getattr(feed, "status", None) != 200 or not feed.feed.get("title"):
        errors.add("Azure", f"feed unreadable (status {getattr(feed, 'status', None)})")
        return entries, None

    patterns = {r: azure_region_pattern(r) for r in AZURE_REGIONS if r != "*"}
    listed: set[str] = set()
    global AZURE_FEED_TEXTS
    AZURE_FEED_TEXTS = []
    for entry in feed.entries:
        title = entry.get("title", "(no title)")
        summary = _clean(entry.get("summary", entry.get("description", "")))
        AZURE_FEED_TEXTS.append(f"{title} {summary}")
        if "*" in AZURE_REGIONS:
            matched = ["all"]
        else:
            matched = [r for r, pattern in patterns.items()
                       if pattern.search(f"{title} {summary}")]
        if not matched:
            log.info("Azure entry names no watched region: %s", title)
            continue
        listed.update(matched)
        if not matches_filter(entry):
            continue
        if not _pub_dt(entry):
            log.warning("Azure entry has no parseable date: %s", title)
        # One Azure event is reworded repeatedly, and whether its ID survives
        # that isn't documented. Keying on the content makes any change a new
        # update, whichever way the feed behaves.
        raw_id = entry.get("id") or entry.get("link") or title
        digest = hashlib.sha1(f"{title}\n{summary}".encode()).hexdigest()[:12]
        entries.append(FeedEntry(
            provider="Azure", region=", ".join(matched), guid=f"{raw_id}#{digest}",
            title=title, summary=summary,
            link=safe_link(entry.get("link", AZURE_STATUS_PAGE), AZURE_STATUS_PAGE),
            published=_pub_date(entry),
            updated=_updated_date(entry),
            is_resolved=bool(AZURE_RESOLVED_TITLE.search(title)),
            published_dt=_pub_dt(entry),
            updated_dt=_updated_dt(entry),
        ))
    return entries, listed


def _get_json(provider: str, url: str, errors: FeedErrors):
    try:
        resp = requests.get(url, timeout=30, headers={"User-Agent": "skyfarer"})
        resp.raise_for_status()
        return resp.json()
    except requests.HTTPError as exc:
        errors.add(provider, f"HTTP {exc.response.status_code}")
    except (requests.RequestException, ValueError) as exc:
        errors.add(provider, type(exc).__name__)
    return None


def fetch_gcp_entries(errors: FeedErrors) -> list[FeedEntry]:
    """Google publishes structured incidents: one stable ID each, location IDs
    such as europe-west2, and an `end` time once an incident is over."""
    entries: list[FeedEntry] = []
    if not GCP_REGIONS:
        return entries
    log.info("Polling GCP  %s", GCP_INCIDENTS_URL)
    incidents = _get_json("GCP", GCP_INCIDENTS_URL, errors)
    if incidents is None:
        return entries

    for incident in incidents:
        locations = {loc.get("id") for key in ("currently_affected_locations",
                                               "previously_affected_locations")
                     for loc in incident.get(key) or []}
        matched = (["all"] if "*" in GCP_REGIONS
                   else [r for r in GCP_REGIONS if r in locations])
        if not matched:
            continue
        products = ", ".join(p.get("title", "") for p in incident.get("affected_products") or [])
        title = incident.get("external_desc") or incident.get("service_name") or "(no title)"
        detail = (incident.get("most_recent_update") or {}).get("text", "")
        summary = _clean(f"{products}: {detail}" if products else detail)[:SUMMARY_LIMIT]
        if not matches_filter({"title": title, "summary": summary}):
            continue
        begin = iso_dt(incident.get("begin"))
        end = iso_dt(incident.get("end"))
        last = end or iso_dt(incident.get("modified")) or begin
        link = GCP_STATUS_PAGE + incident.get("uri", "")
        entries.append(FeedEntry(
            provider="GCP", region=", ".join(matched), guid=f"gcp:{incident.get('id')}",
            title=title, summary=summary,
            link=safe_link(link, GCP_STATUS_PAGE),
            published=fmt_dt(begin),
            updated=fmt_dt(last),
            is_resolved=end is not None,
            published_dt=begin,
            updated_dt=last,
        ))
    return entries


# ─── Statuspage JSON (DigitalOcean, Linode, Cloudflare, Scaleway) ───────────

def statuspage_entry(provider: StatuspageProvider, item: dict,
                     maintenance: bool) -> Optional[FeedEntry]:
    """One incident or scheduled maintenance from the Statuspage API, or None
    if it touches no watched region. Regions are matched against the names of
    the affected components and the title, not the update text, which tends
    to list every product the provider has."""
    components = [c.get("name", "") for c in item.get("components") or []]
    title = item.get("name") or "(no title)"
    matched = provider.match(components, title)
    if not matched:
        return None

    updates = item.get("incident_updates") or []   # newest first
    latest = updates[0] if updates else {}
    status = (item.get("status") or "").lower()
    detail = _clean(latest.get("body", ""))
    if latest.get("status"):
        detail = f"{latest['status'].replace('_', ' ').capitalize()}: {detail}"
    affected = ", ".join(components)
    summary = (f"{detail} (Affects: {affected})" if affected else detail)[:SUMMARY_LIMIT]
    if not matches_filter({"title": title, "summary": summary}):
        return None

    if maintenance:
        start = iso_dt(item.get("scheduled_for")) or iso_dt(item.get("created_at"))
    else:
        start = iso_dt(item.get("started_at")) or iso_dt(item.get("created_at"))
    last = (iso_dt(item.get("resolved_at")) or iso_dt(item.get("updated_at"))
            or start)
    link = f"{provider.base_url}/incidents/{item.get('id', '')}"
    return FeedEntry(
        provider=provider.name, region=", ".join(matched),
        guid=f"{provider.guid_prefix}:{item.get('id')}",
        title=title, summary=summary,
        link=safe_link(link, provider.base_url),
        published=fmt_dt(start), updated=fmt_dt(last),
        is_resolved=status in STATUSPAGE_DONE,
        published_dt=start, updated_dt=last,
        is_maintenance=maintenance,
        scheduled_until=(iso_dt(item.get("scheduled_until")) if maintenance else None),
    )


def fetch_statuspage_entries(provider: StatuspageProvider,
                             errors: FeedErrors) -> list[FeedEntry]:
    entries: list[FeedEntry] = []
    if not provider.regions:
        return entries
    for path, key, maintenance in (
            ("incidents.json", "incidents", False),
            ("scheduled-maintenances.json", "scheduled_maintenances", True)):
        url = f"{provider.base_url}/api/v2/{path}"
        log.info("Polling %s  %s", provider.name, url)
        data = provider.get_json(url, errors)
        if not isinstance(data, dict):
            continue
        for item in data.get(key) or []:
            entry = statuspage_entry(provider, item, maintenance)
            if entry:
                entries.append(entry)
    return entries


# ─── Hetzner ────────────────────────────────────────────────────────────────

def hetzner_entry(entry) -> tuple[str, Optional[FeedEntry]]:
    """Returns the notice's stable ID, and the entry if it touches a watched
    region. Hetzner's entry IDs end in an update counter
    (.../<uuid>/3), so the ID without it is the one that lasts."""
    raw_id = entry.get("id") or entry.get("link") or entry.get("title", "")
    notice_id = re.sub(r"/\d+$", "", raw_id)
    title = entry.get("title", "(no title)")
    content = ""
    if entry.get("content"):
        content = entry["content"][0].get("value", "")
    content = content or entry.get("summary", "")
    categories = [t.get("term", "") for t in entry.get("tags") or []]
    text = _clean(HETZNER_SCHEDULE.sub(" ", content))

    matched = _match_regions(HETZNER_REGIONS, " | ".join([title, *categories, text]))
    if not matched:
        return notice_id, None
    if not matches_filter({"title": title, "summary": text}):
        return notice_id, None

    words = [w.strip().lower() for w in HETZNER_STATUS.findall(content)]
    status = next((w for w in words if w != "update"), "")
    start = iso_dt((HETZNER_START.search(content) or [None, None])[1]) or _pub_dt(entry)
    updated = _updated_dt(entry) or start
    is_maintenance = ("maintenance" in title.lower()
                      or any(w in HETZNER_MAINTENANCE_WORDS for w in words)
                      or bool(start and start > datetime.now(timezone.utc)))
    summary = text[:SUMMARY_LIMIT]
    if status:
        summary = f"{status.replace('_', ' ').capitalize()}: {summary}"[:SUMMARY_LIMIT]
    return notice_id, FeedEntry(
        provider="Hetzner", region=", ".join(matched),
        guid=f"hetzner:{notice_id.rsplit('/', 1)[-1]}",
        title=title, summary=summary,
        link=safe_link(entry.get("link", HETZNER_STATUS_PAGE), HETZNER_STATUS_PAGE),
        published=fmt_dt(start), updated=fmt_dt(updated),
        is_resolved=status in HETZNER_DONE,
        published_dt=start, updated_dt=updated,
        is_maintenance=is_maintenance,
    )


def fetch_hetzner_entries(errors: FeedErrors) -> tuple[list[FeedEntry], Optional[set[str]]]:
    """Like Azure, Hetzner's feed only lists current and upcoming notices, so
    a notice that leaves it has ended. The second value is the guid of every
    notice listed, or None unless the feed was definitely read."""
    entries: list[FeedEntry] = []
    if not HETZNER_REGIONS:
        return entries, None
    log.info("Polling Hetzner  %s", HETZNER_FEED_URL)
    feed = _parse("Hetzner", HETZNER_FEED_URL, errors)
    if feed is None:
        return entries, None
    if not feed.feed.get("title"):
        errors.add("Hetzner", "feed unreadable")
        return entries, None
    listed: set[str] = set()
    for raw in feed.entries:
        notice_id, entry = hetzner_entry(raw)
        listed.add(f"hetzner:{notice_id.rsplit('/', 1)[-1]}")
        if entry:
            entries.append(entry)
    return entries, listed


# ─── Slack and GitLab (GH #85): their own JSON, read like the others ────────
# Neither page uses the Statuspage API. Slack lists only active incidents, so
# one that leaves the list has ended; GitLab (Status.io) lists current incidents,
# each with its messages and a numeric state. Both are watched by service or
# component name, like Statuspage.

def _latest_text(updates: list, key: str = "body") -> str:
    """The text of the newest update, by its date when it has one."""
    dated = [u for u in updates if isinstance(u, dict)]
    if not dated:
        return ""
    newest = max(dated, key=lambda u: str(u.get("date_created") or u.get("datetime") or ""))
    return _clean(newest.get(key) or newest.get("details") or "")


def slack_entry(provider: StatuspageProvider, item: dict) -> Optional[FeedEntry]:
    """One active Slack incident, or None if it touches no watched service."""
    services = [str(s) for s in item.get("services") or []]
    title = item.get("title") or "(no title)"
    matched = provider.match(services, title)
    if not matched:
        return None
    kind = (item.get("type") or "incident").capitalize()
    status = (item.get("status") or "").replace("_", " ")
    detail = _latest_text(item.get("notes") or [])
    summary = f"{kind}: {status}. {detail}".strip()
    if services:
        summary = f"{summary} (Affects: {', '.join(services)})"
    start = iso_dt(item.get("date_created")) or datetime.now(timezone.utc)
    last = iso_dt(item.get("date_updated")) or start
    guid = f"{provider.guid_prefix}:{item.get('id')}"
    return FeedEntry(
        provider=provider.name, region=", ".join(matched), guid=guid,
        title=title, summary=summary[:SUMMARY_LIMIT],
        link=safe_link(item.get("url") or provider.base_url, provider.base_url),
        published=fmt_dt(start), updated=fmt_dt(last),
        is_resolved=False, published_dt=start, updated_dt=last,
    )


def fetch_slack_entries(provider: StatuspageProvider,
                        errors: FeedErrors) -> tuple[list[FeedEntry], Optional[set[str]]]:
    """The second value is the guid of every active incident listed, or None
    unless the page was definitely read (so an unreadable page closes nothing)."""
    entries: list[FeedEntry] = []
    if not provider.regions:
        return entries, None
    log.info("Polling Slack  %s", SLACK_CURRENT_URL)
    data = provider.get_json(SLACK_CURRENT_URL, errors)
    if not isinstance(data, dict) or not isinstance(data.get("active_incidents"), list):
        return entries, None
    listed: set[str] = set()
    for item in data["active_incidents"]:
        if not isinstance(item, dict):
            continue
        listed.add(f"{provider.guid_prefix}:{item.get('id')}")
        entry = slack_entry(provider, item)
        if entry:
            entries.append(entry)
    return entries, listed


def statusio_entry(provider: StatuspageProvider, item: dict) -> Optional[FeedEntry]:
    """One Status.io incident, or None if it touches no watched component.
    Shape: name, _id, datetime_open, messages[] (details, state, status, datetime),
    components_affected[] (name)."""
    components = [str(c.get("name", "")) for c in item.get("components_affected") or []
                  if isinstance(c, dict) and c.get("name")]
    title = item.get("name") or "(no title)"
    matched = provider.match(components, title)
    if not matched:
        return None
    messages = [m for m in item.get("messages") or [] if isinstance(m, dict)]
    newest = max(messages, key=lambda m: str(m.get("datetime") or ""), default={})
    label = STATUSIO_STATE.get(newest.get("state"), "")
    impact = STATUSIO_IMPACT.get(newest.get("status"), "")
    head = " / ".join(x for x in (label, impact) if x)
    detail = _clean(newest.get("details") or "")
    summary = f"{head}: {detail}" if head and detail else (head or detail)
    if components:
        affects = f"(Affects: {', '.join(components)})"
        summary = f"{summary} {affects}" if summary else affects
    opened = iso_dt(item.get("datetime_open"))
    dates = [d for d in (iso_dt(m.get("datetime")) for m in messages) if d]
    start = opened or min(dates, default=None) or datetime.now(timezone.utc)
    last = max([start] + dates)
    return FeedEntry(
        provider=provider.name, region=", ".join(matched),
        guid=f"{provider.guid_prefix}:{item.get('_id') or item.get('id')}",
        title=title, summary=summary[:SUMMARY_LIMIT],
        link=provider.base_url,
        published=fmt_dt(start), updated=fmt_dt(last),
        is_resolved=newest.get("state") == STATUSIO_RESOLVED,
        published_dt=start, updated_dt=last,
    )


def fetch_statusio_entries(provider: StatuspageProvider,
                           errors: FeedErrors) -> tuple[list[FeedEntry], Optional[set[str]]]:
    """Like fetch_slack_entries: the second value lists every incident ID the
    page gave, or None unless the page was definitely read."""
    entries: list[FeedEntry] = []
    if not provider.regions:
        return entries, None
    log.info("Polling %s  %s", provider.name, GITLAB_STATUS_URL)
    data = provider.get_json(GITLAB_STATUS_URL, errors)
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, dict) or not isinstance(result.get("incidents"), list):
        return entries, None
    listed: set[str] = set()
    for item in result["incidents"]:
        if not isinstance(item, dict):
            continue
        listed.add(f"{provider.guid_prefix}:{item.get('_id') or item.get('id')}")
        entry = statusio_entry(provider, item)
        if entry:
            entries.append(entry)
    return entries, listed


# ─── Datadog (GH #85): incidents-only RSS, one site ─────────────────────────
# The site is picked on the Providers page; its DATADOG_REGIONS setting holds
# that one site code. The history feed lists recent incidents, open and
# resolved, with each update labelled by its status word (the same markup the
# Statuspage feeds use). It names no components, so the dashboard says only
# whether an incident is open. Each address answered history.rss with 200 on
# 2026-12-29; the Statuspage JSON answered 403 on all nine.
DATADOG_SITES = {
    "US1": "https://status.datadoghq.com",
    "US3": "https://status.us3.datadoghq.com",
    "US5": "https://status.us5.datadoghq.com",
    "EU1": "https://status.datadoghq.eu",
    "AP1": "https://status.ap1.datadoghq.com",
    "AP2": "https://status.ap2.datadoghq.com",
    "UK1": "https://status.uk1.datadoghq.com",
    "US1-FED": "https://status.ddog-gov.com",
    "US2-FED": "https://status.us2.ddog-gov.com",
}
DATADOG_NO_OPEN = "No open incident reported"


def datadog_feed_url(site: str) -> str:
    return f"{DATADOG_SITES[site]}/history.rss"


def datadog_entry(site: str, entry) -> Optional[FeedEntry]:
    """One Datadog history item, open or resolved, or None if the keyword
    filter drops it. Its guid is the feed's own ID for the item."""
    title = entry.get("title", "(no title)")
    text = _clean(entry.get("summary", entry.get("description", "")))
    if not matches_filter({"title": title, "summary": text}):
        return None
    base = DATADOG_SITES[site]
    start = _pub_dt(entry) or datetime.now(timezone.utc)
    last = _updated_dt(entry) or start
    ident = entry.get("id") or entry.get("link") or title
    return FeedEntry(
        provider="Datadog", region=site, guid=f"datadog:{site}:{ident}",
        title=title, summary=text[:SUMMARY_LIMIT],
        link=safe_link(entry.get("link", base), base),
        published=fmt_dt(start), updated=fmt_dt(last),
        is_resolved=_is_resolved(entry),
        published_dt=start, updated_dt=last,
    )


def fetch_datadog_entries(errors: FeedErrors) -> list[FeedEntry]:
    """Read the chosen site's history feed. An unreadable feed gives nothing,
    so it closes nothing either."""
    sites = [s for s in DATADOG_REGIONS if s in DATADOG_SITES]
    if not sites:
        return []
    site = sites[0]
    url = datadog_feed_url(site)
    log.info("Polling Datadog %s  %s", site, url)
    feed = _parse("Datadog", url, errors)
    if feed is None:
        return []
    if not feed.feed.get("title"):
        errors.add("Datadog", "feed unreadable")
        return []
    entries = []
    for raw in feed.entries:
        entry = datadog_entry(site, raw)
        if entry:
            entries.append(entry)
    return entries
