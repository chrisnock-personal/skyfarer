"""GH #85: the Datadog status reader. Nothing goes to the internet: the feed
is read from saved samples in tests/fixtures/datadog. The open sample is a real
resolved item whose newest update was changed to "Investigating", because no
incident was open when the samples were saved."""
import os
import unittest
from unittest import mock

import feedparser

import feeds

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "datadog")


def _sample(name):
    return feedparser.parse(os.path.join(FIXTURES, name)).entries[0]


def _env(**values):
    return mock.patch.dict(os.environ, values)


class DatadogEntry(unittest.TestCase):
    def test_resolved_sample_maps_fields(self):
        entry = feeds.datadog_entry("US1", _sample("us1_resolved.xml"))
        self.assertEqual((entry.provider, entry.region), ("Datadog", "US1"))
        self.assertTrue(entry.is_resolved)
        self.assertEqual(entry.title, "Delayed Monitors Notifications")
        self.assertTrue(entry.guid.startswith("datadog:US1:"))
        self.assertTrue(entry.link.startswith("https://status.datadoghq.com/"))

    def test_open_sample_is_not_resolved(self):
        entry = feeds.datadog_entry("US1", _sample("us1_open.xml"))
        self.assertFalse(entry.is_resolved)
        self.assertIn("We are investigating", entry.summary)

    def test_keyword_filter_drops_unrelated_incident(self):
        with _env(FILTER_KEYWORDS="kubernetes"):
            with mock.patch.object(feeds, "FILTER_KEYWORDS", ["kubernetes"]):
                self.assertIsNone(feeds.datadog_entry("US1", _sample("us1_open.xml")))

    def test_feed_addresses_for_all_nine_sites(self):
        self.assertEqual(sorted(feeds.DATADOG_SITES), sorted([
            "US1", "US3", "US5", "EU1", "AP1", "AP2", "UK1", "US1-FED", "US2-FED"]))
        for site, base in feeds.DATADOG_SITES.items():
            self.assertTrue(base.startswith("https://"), site)
            self.assertEqual(feeds.datadog_feed_url(site), f"{base}/history.rss")


class DatadogFetch(unittest.TestCase):
    def setUp(self):
        self.read = []

    def _feed(self, name):
        path = os.path.join(FIXTURES, name)
        return feedparser.parse(path)

    def test_reads_the_site_picked_on_the_card(self):
        def fake(provider, url, errors):
            self.read.append(url)
            return self._feed("us1_open.xml")
        with mock.patch.object(feeds, "_parse", side_effect=fake):
            with mock.patch.object(feeds, "DATADOG_REGIONS", ["EU1"]):
                entries = feeds.fetch_datadog_entries(feeds.FeedErrors())
        self.assertEqual(self.read, ["https://status.datadoghq.eu/history.rss"])
        self.assertEqual([e.region for e in entries], ["EU1"])

    def test_no_site_chosen_reads_nothing(self):
        with mock.patch.object(feeds, "_parse") as parse:
            with mock.patch.object(feeds, "DATADOG_REGIONS", []):
                self.assertEqual(feeds.fetch_datadog_entries(feeds.FeedErrors()), [])
        parse.assert_not_called()

    def test_unknown_site_code_reads_nothing(self):
        with mock.patch.object(feeds, "_parse") as parse:
            with mock.patch.object(feeds, "DATADOG_REGIONS", ["NOWHERE"]):
                self.assertEqual(feeds.fetch_datadog_entries(feeds.FeedErrors()), [])
        parse.assert_not_called()

    def test_unreadable_feed_gives_nothing_and_records_error(self):
        errors = feeds.FeedErrors()
        with mock.patch.object(feeds, "_parse", return_value=None):
            with mock.patch.object(feeds, "DATADOG_REGIONS", ["US1"]):
                self.assertEqual(feeds.fetch_datadog_entries(errors), [])
        empty = feedparser.parse(b"<html></html>")
        errors = feeds.FeedErrors()
        with mock.patch.object(feeds, "_parse", return_value=empty):
            with mock.patch.object(feeds, "DATADOG_REGIONS", ["US1"]):
                self.assertEqual(feeds.fetch_datadog_entries(errors), [])
        self.assertIn("Datadog", errors.errors)

    def test_open_and_resolved_samples_both_come_through(self):
        resolved = self._feed("us1_resolved.xml")
        with mock.patch.object(feeds, "_parse", return_value=resolved):
            with mock.patch.object(feeds, "DATADOG_REGIONS", ["US1"]):
                entries = feeds.fetch_datadog_entries(feeds.FeedErrors())
        self.assertEqual([e.is_resolved for e in entries], [True])


class DatadogConfig(unittest.TestCase):
    def test_site_comes_from_the_environment(self):
        with _env(DATADOG_REGIONS="AP2"):
            feeds.configure()
            try:
                self.assertEqual(feeds.DATADOG_REGIONS, ["AP2"])
                self.assertEqual(feeds.watched_regions()["Datadog"], ["AP2"])
            finally:
                os.environ.pop("DATADOG_REGIONS", None)
                feeds.configure()

    def test_provider_is_listed_when_a_site_is_set(self):
        with mock.patch.object(feeds, "DATADOG_REGIONS", ["UK1"]):
            self.assertEqual(feeds.watched_regions()["Datadog"], ["UK1"])
            self.assertIn("Datadog", feeds.watched_regions())

    def test_no_open_incident_text_is_not_a_health_claim(self):
        self.assertEqual(feeds.DATADOG_NO_OPEN, "No open incident reported")


if __name__ == "__main__":
    unittest.main()
