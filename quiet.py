"""Quiet hours and provider mutes: pause paging while tickets still record.

One small JSON document in the database, read by the poller when it queues
notices and written by the Channels page."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo


def clock(value: str) -> Optional[int]:
    """'22:00' as minutes after midnight, or None if it isn't a time."""
    try:
        parsed = datetime.strptime(value.strip(), "%H:%M")
    except ValueError:
        return None
    return parsed.hour * 60 + parsed.minute


def zone(name: str):
    try:
        return ZoneInfo(name)
    except Exception:  # unknown or empty name, or no time zone data
        return timezone.utc


def zone_name(name: str) -> str:
    return "UTC" if zone(name) is timezone.utc else name


def is_quiet(config: dict, now: datetime) -> bool:
    """Is `now` inside the daily quiet window, on the window's own clock?"""
    start, end = clock(config.get("from", "")), clock(config.get("to", ""))
    if start is None or end is None or start == end:
        return False
    local = now.astimezone(zone(config.get("tz", "")))
    minute = local.hour * 60 + local.minute
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end  # over midnight


def mutes(config: dict, now: datetime) -> dict[str, datetime]:
    """Providers muted right now, with when each mute ends."""
    out = {}
    for provider, until in (config.get("mutes") or {}).items():
        end = datetime.fromisoformat(until)
        if end > now:
            out[provider] = end
    return out


def channel_window(config: dict, channel: str) -> dict:
    """One channel's own quiet hours ({} if it has none)."""
    return (config.get("channels") or {}).get(channel) or {}


def paused(config: dict, provider: str, now: datetime, channel: str = "") -> bool:
    """A channel's own quiet hours add to the shared ones and the mutes."""
    return (is_quiet(config, now) or provider in mutes(config, now)
            or is_quiet(channel_window(config, channel), now))


def next_time(hhmm: str, tz: str, now: datetime) -> Optional[datetime]:
    """The next moment the clock in `tz` reads `hhmm`."""
    minutes = clock(hhmm)
    if minutes is None:
        return None
    local = now.astimezone(zone(tz))
    end = local.replace(hour=minutes // 60, minute=minutes % 60, second=0, microsecond=0)
    if end <= local:
        end += timedelta(days=1)
    return end.astimezone(timezone.utc)
