"""GH #52: OVH scheduled notices give their window end, and an open window that moves is stored again.
Fixtures copy the public OVH feed text (checked 2026-12-28); no network."""
import unittest
from datetime import datetime, timezone
from unittest import mock

import feeds
import poller

REAL_NOTICE = (
    "<p><strong>THIS IS A SCHEDULED EVENT Feb <var data-var='date'>9</var>, <var data-var='year'>2027</var>, "
    "<var data-var='time'>09:00</var> UTC &nbsp;-&nbsp; Feb <var data-var='date'>11</var>, "
    "<var data-var='year'>2027</var>, <var data-var='time'>17:00</var> UTC</strong></p>"
    "<p>Planned work on the network.</p>"
    "<p><b>Start time :</b> 09/02/2027 09:00 UTC<br /><b>End time :</b> 11/02/2027 17:00 UTC<br /></p>"
)
SAME_DAY = ("<p><strong>THIS IS A SCHEDULED EVENT Jan <var data-var='date'>13</var>, "
            "<var data-var='year'>2027</var>, <var data-var='time'>09:30</var> &nbsp;-&nbsp; "
            "<var data-var='time'>11:00</var> UTC</strong></p>")
NO_END = "<p>THIS IS A SCHEDULED EVENT with no times given.</p>"
UTC = timezone.utc


class OvhWindowEnd(unittest.TestCase):
    def test_end_line_of_a_real_multi_day_notice(self):
        self.assertEqual(feeds.ovh_window_end(REAL_NOTICE), datetime(2027, 2, 11, 17, 0, tzinfo=UTC))

    def test_same_day_header_gives_the_end_time_on_the_same_day(self):
        self.assertEqual(feeds.ovh_window_end(SAME_DAY), datetime(2027, 1, 13, 11, 0, tzinfo=UTC))

    def test_no_stated_end_gives_none(self):
        self.assertIsNone(feeds.ovh_window_end(NO_END))
        self.assertIsNone(feeds.ovh_window_end(""))

    def test_day_month_order_is_day_first_in_the_end_line(self):
        raw = "<b>End time :</b> 03/04/2027 08:15 UTC"
        self.assertEqual(feeds.ovh_window_end(raw), datetime(2027, 4, 3, 8, 15, tzinfo=UTC))


def window_entry(start, until):
    return feeds.FeedEntry(provider="OVH", region="GRA", guid="ovh-1", title="Maintenance", summary="",
                           link="", published="", updated="", is_resolved=False, published_dt=start,
                           updated_dt=start, is_maintenance=True, scheduled_until=until)


class WindowSync(unittest.TestCase):
    START = datetime(2027, 2, 9, 9, 0, tzinfo=UTC)
    END = datetime(2027, 2, 11, 17, 0, tzinfo=UTC)

    def rec(self, start, until):
        return {"id": 7, "guid": "ovh-1", "detected_at": start, "scheduled_until": until}

    def test_an_unchanged_window_is_not_written(self):
        with mock.patch("db.refresh_window") as write:
            poller._sync_window(None, self.rec(self.START, self.END), window_entry(self.START, self.END))
        write.assert_not_called()

    def test_a_moved_window_is_written_again(self):
        moved = datetime(2027, 2, 10, 9, 0, tzinfo=UTC)
        with mock.patch("db.refresh_window") as write:
            poller._sync_window(None, self.rec(self.START, self.END), window_entry(moved, self.END + (moved - self.START)))
        write.assert_called_once()
        self.assertEqual(write.call_args.kwargs["start"], moved)

    def test_an_extended_window_is_written_again(self):
        longer = datetime(2027, 2, 12, 9, 0, tzinfo=UTC)
        with mock.patch("db.refresh_window") as write:
            poller._sync_window(None, self.rec(self.START, self.END), window_entry(self.START, longer))
        self.assertEqual(write.call_args.kwargs["until"], longer)

    def test_an_old_row_without_an_end_gets_it_on_the_next_poll(self):
        with mock.patch("db.refresh_window") as write:
            poller._sync_window(None, self.rec(self.START, None), window_entry(self.START, self.END))
        write.assert_called_once()
        self.assertEqual(write.call_args.kwargs["until"], self.END)


if __name__ == "__main__":
    unittest.main()
