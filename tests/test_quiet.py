"""GH #48: quiet hours and provider mutes pause paging, never tickets."""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402
import notifiers  # noqa: E402
import quiet  # noqa: E402

NIGHT = {"from": "22:00", "to": "07:00", "tz": "Europe/London"}


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


class Windows(unittest.TestCase):
    def test_window_over_midnight(self):
        for hour, expected in ((21, False), (22, True), (2, True), (6, True), (7, False), (12, False)):
            self.assertEqual(quiet.is_quiet(NIGHT, utc(2026, 1, 10, hour)), expected, hour)

    def test_follows_the_clock_change(self):
        # London is UTC in January and UTC+1 in July.
        self.assertFalse(quiet.is_quiet(NIGHT, utc(2026, 1, 10, 21, 30)))
        self.assertTrue(quiet.is_quiet(NIGHT, utc(2026, 7, 10, 21, 30)))

    def test_nothing_set_is_never_quiet(self):
        for config in ({}, {"from": "22:00"}, {"from": "08:00", "to": "08:00"}):
            self.assertFalse(quiet.is_quiet(config, utc(2026, 1, 10, 23)))

    def test_mute_ends(self):
        config = {"mutes": {"AWS": utc(2026, 1, 10, 18).isoformat()}}
        self.assertTrue(quiet.paused(config, "AWS", utc(2026, 1, 10, 17)))
        self.assertFalse(quiet.paused(config, "Azure", utc(2026, 1, 10, 17)))
        self.assertFalse(quiet.paused(config, "AWS", utc(2026, 1, 10, 18)))

    def test_a_channels_own_hours_pause_only_that_channel(self):
        config = {"channels": {"pagerduty": NIGHT}}
        night = utc(2026, 1, 10, 23)
        self.assertTrue(quiet.paused(config, "AWS", night, "pagerduty"))
        self.assertFalse(quiet.paused(config, "AWS", night, "teams"))
        self.assertFalse(quiet.paused(config, "AWS", utc(2026, 1, 10, 12), "pagerduty"))

    def test_next_time_is_today_or_tomorrow(self):
        now = utc(2026, 1, 10, 17)
        self.assertEqual(quiet.next_time("18:00", "UTC", now), utc(2026, 1, 10, 18))
        self.assertEqual(quiet.next_time("09:00", "UTC", now), utc(2026, 1, 11, 9))
        self.assertIsNone(quiet.next_time("", "UTC", now))


class Enqueue(unittest.TestCase):
    """What gets queued, with one ticket channel and one alert channel."""

    def setUp(self):
        self.queued, self.held, self.config = [], [], {}
        for target, name, value in (
                (notifiers, "enabled_channels", lambda: ["zendesk", "pagerduty"]),
                (db, "add_notification", lambda conn, **kw: self.queued.append((kw["channel"], kw["event"]))),
                (db, "was_notified", lambda conn, i, channel: (channel, "opened") in self.queued),
                (db, "pause_settings", lambda conn: self.config),
                (db, "hold_alert", lambda conn, i: self.held.append(i))):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def mute(self):
        until = datetime.now(timezone.utc) + timedelta(hours=1)
        self.config = {"mutes": {"AWS": until.isoformat()}}

    def send(self, *events):
        for event in events:
            notifiers.enqueue(None, 1, event, {"provider": "AWS"})

    def alerts(self):
        return [event for channel, event in self.queued if channel == "pagerduty"]

    def test_a_channels_own_quiet_hours_hold_its_alert(self):
        now = datetime.now(timezone.utc)
        window = {"from": f"{now - timedelta(hours=1):%H:%M}",
                  "to": f"{now + timedelta(hours=1):%H:%M}", "tz": "UTC"}
        self.config = {"channels": {"pagerduty": window}}
        self.send("opened", "resolved")
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.held, [1])
        self.assertEqual(self.queued, [("zendesk", "opened"), ("zendesk", "resolved")])

    def test_opened_and_resolved_while_paused_stays_silent(self):
        self.mute()
        self.send("opened", "resolved")
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.held, [1])
        self.assertEqual(self.queued, [("zendesk", "opened"), ("zendesk", "resolved")])

    def test_resolved_after_the_pause_stays_silent_too(self):
        self.mute()
        self.send("opened")
        self.config = {}
        self.send("resolved")
        self.assertEqual(self.alerts(), [])

    def test_an_ending_still_goes_to_a_channel_that_heard_the_opening(self):
        self.send("opened")
        self.mute()
        self.send("resolved")
        self.assertEqual(self.alerts(), ["opened", "resolved"])


if __name__ == "__main__":
    unittest.main()
