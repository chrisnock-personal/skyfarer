"""GH #52: the calendar feed's text format and token checks (no database needed)."""
import os
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import calendar_feed  # noqa: E402
import settings  # noqa: E402

NOW = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)


def row(**extra):
    base = {
        "guid": "statuspage:abc123", "provider": "npm", "region": "Registry",
        "title": "Planned registry work", "link": "https://status.npmjs.org/incidents/abc123",
        "state": "open", "detected_at": datetime(2027, 1, 5, 2, 0, tzinfo=timezone.utc),
        "scheduled_until": datetime(2027, 1, 5, 4, 30, tzinfo=timezone.utc),
    }
    base.update(extra)
    return base


def unfold(text: str) -> list[str]:
    return re.sub(r"\r\n[ \t]", "", text).split("\r\n")


class CalendarText(unittest.TestCase):
    def test_zero_events_is_a_valid_empty_calendar(self):
        body = calendar_feed.build_ics([], NOW).decode("utf-8")
        lines = unfold(body)
        self.assertEqual(lines[0], "BEGIN:VCALENDAR")
        self.assertEqual(lines[-2], "END:VCALENDAR")
        self.assertNotIn("BEGIN:VEVENT", body)
        self.assertTrue(body.endswith("\r\n"))
        self.assertNotIn("\n", body.replace("\r\n", ""))

    def test_several_events_have_utc_times_and_a_uid(self):
        rows = [row(), row(guid="statuspage:def456", title="Second window",
                           detected_at=datetime(2027, 1, 9, 22, 0, tzinfo=timezone.utc),
                           scheduled_until=datetime(2027, 1, 10, 1, 0, tzinfo=timezone.utc))]
        lines = unfold(calendar_feed.build_ics(rows, NOW).decode("utf-8"))
        self.assertEqual(lines.count("BEGIN:VEVENT"), 2)
        self.assertIn("UID:statuspage:abc123@skyfarer", lines)
        self.assertIn("DTSTART:20270105T020000Z", lines)
        self.assertIn("DTEND:20270105T043000Z", lines)
        self.assertIn("DTSTART:20270109T220000Z", lines)
        self.assertIn("DTEND:20270110T010000Z", lines)
        self.assertIn("DTSTAMP:20261228T090000Z", lines)

    def test_no_published_end_uses_one_hour_and_says_so(self):
        rows = [row(scheduled_until=None)]
        lines = unfold(calendar_feed.build_ics(rows, NOW).decode("utf-8"))
        self.assertIn("DTEND:20270105T030000Z", lines)
        description = next(line for line in lines if line.startswith("DESCRIPTION:"))
        self.assertIn("End time not published", description)

    def test_an_end_before_the_start_is_not_used(self):
        rows = [row(scheduled_until=datetime(2027, 1, 5, 1, 0, tzinfo=timezone.utc))]
        lines = unfold(calendar_feed.build_ics(rows, NOW).decode("utf-8"))
        self.assertIn("DTEND:20270105T030000Z", lines)

    def test_a_changed_window_keeps_the_same_uid(self):
        first = unfold(calendar_feed.build_ics([row()], NOW).decode("utf-8"))
        moved = unfold(calendar_feed.build_ics(
            [row(scheduled_until=datetime(2027, 1, 6, 0, 0, tzinfo=timezone.utc))], NOW).decode("utf-8"))
        uid = "UID:statuspage:abc123@skyfarer"
        self.assertIn(uid, first)
        self.assertIn(uid, moved)
        self.assertNotEqual(first, moved)

    def test_text_is_escaped(self):
        rows = [row(title="Upgrade, then restart; check\nall hosts")]
        body = calendar_feed.build_ics(rows, NOW).decode("utf-8")
        summary = next(line for line in unfold(body) if line.startswith("SUMMARY:"))
        self.assertIn("\\,", summary)
        self.assertIn("\\;", summary)
        self.assertIn("\\n", summary)
        self.assertNotIn("\n", summary)

    def test_long_lines_are_folded_at_75_octets(self):
        title = "Long maintenance " * 20
        body = calendar_feed.build_ics([row(title=title)], NOW).decode("utf-8")
        for physical in body.split("\r\n"):
            self.assertLessEqual(len(physical.encode("utf-8")), 75, physical)
        summary = next(line for line in unfold(body) if line.startswith("SUMMARY:"))
        self.assertIn(title, summary)

    def test_folding_keeps_multibyte_characters_whole(self):
        title = "Wartung über Nacht " * 8
        body = calendar_feed.build_ics([row(title=title)], NOW).decode("utf-8")
        summary = next(line for line in unfold(body) if line.startswith("SUMMARY:"))
        self.assertIn(title, summary)


class FeedTokens(unittest.TestCase):
    def test_a_calendar_link_is_refused_without_the_calendar_prefix(self):
        # The prefix check runs before any database call, so no connection is needed.
        self.assertIsNone(settings.calendar_feed_by_token(None, "sk_live_not_a_calendar_link"))
        self.assertIsNone(settings.calendar_feed_by_token(None, ""))


if __name__ == "__main__":
    unittest.main()
