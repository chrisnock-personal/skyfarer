"""GH #47: status feeds added by address."""
import unittest
from unittest import mock

import custom_feeds
import feeds


def _feed(**changes):
    values = dict(name="Example Cloud", env="", default_url="https://status.example.net",
                  feed_id=3)
    return feeds.CustomFeed(**{**values, **changes})


def _item(title, *components):
    return {"id": "abc", "name": title, "status": "investigating",
            "components": [{"name": c} for c in components],
            "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
            "incident_updates": [{"body": "Sample update."}]}


class Addresses(unittest.TestCase):
    def test_page_or_json_address(self):
        for typed in ("https://status.example.net/",
                      " https://Status.Example.net/api/v2/status.json "):
            self.assertEqual(custom_feeds.base_url(typed), "https://status.example.net")

    def test_refused_addresses(self):
        for typed in ("http://status.example.net", "status.example.net",
                      "https://user:pw@status.example.net", "https://status.example.net/?t=1"):
            with self.assertRaises(feeds.FeedProblem, msg=typed):
                custom_feeds.base_url(typed)

    def test_redirect_off_https_is_refused(self):
        reply = mock.MagicMock(is_redirect=True, headers={"Location": "http://example.net/x"})
        reply.__enter__.return_value = reply
        with mock.patch.object(feeds.requests, "get", return_value=reply) as get:
            with self.assertRaisesRegex(feeds.FeedProblem, "away from https"):
                feeds.fetch_https_json("https://status.example.net/x")
        self.assertEqual(get.call_count, 1)

    def test_oversized_feed_is_refused(self):
        reply = mock.MagicMock(is_redirect=False, status_code=200)
        reply.__enter__.return_value = reply
        reply.iter_content.return_value = [b"x" * (feeds.FEED_BYTES_LIMIT + 1)]
        with mock.patch.object(feeds.requests, "get", return_value=reply):
            with self.assertRaisesRegex(feeds.FeedProblem, "too large"):
                feeds.fetch_https_json("https://status.example.net/x")

    def test_json_that_is_not_a_feed(self):
        with mock.patch.object(feeds, "fetch_https_json", return_value={"ok": True}):
            with self.assertRaises(feeds.FeedProblem):
                custom_feeds.probe("https://status.example.net")


class Names(unittest.TestCase):
    def test_refused_names(self):
        for name in ("", "x" * 41, "a: b", "a; b", "github", "All", "GitHub API"):
            self.assertIsNotNone(custom_feeds.name_problem(name, [], ["GitHub"]), name)
        self.assertIsNone(custom_feeds.name_problem("Example Cloud", ["Other"], ["GitHub"]))


class Matching(unittest.TestCase):
    def test_everything_is_kept_by_default(self):
        entry = feeds.statuspage_entry(_feed(), _item("Errors", "API"), False)
        self.assertEqual((entry.provider, entry.region, entry.guid),
                         ("Example Cloud", "all", "feed3:abc"))
        self.assertEqual(entry.link, "https://status.example.net/incidents/abc")

    def test_chosen_components_only(self):
        feed = _feed(selected=("Europe (West)", "API"))
        self.assertEqual(
            feeds.statuspage_entry(feed, _item("Errors", "Europe (West)"), False).region,
            "Europe (West)")
        self.assertIsNone(feeds.statuspage_entry(feed, _item("Errors", "Web"), False))
        # A component's name is matched whole, not found inside another's.
        self.assertIsNone(feeds.statuspage_entry(feed, _item("Errors", "API Gateway"), False))

    def test_switched_off_or_nothing_selected(self):
        for feed in (_feed(enabled=False), _feed(selected=())):
            self.assertEqual(feed.regions, [])

    def test_added_feeds_are_listed_after_built_ins(self):
        self.addCleanup(feeds.set_custom, ())
        feeds.set_custom([_feed()])
        self.assertEqual(feeds.provider_names()[-1], "Example Cloud")
        self.assertEqual(feeds.watched_regions()["Example Cloud"], ["*"])

    def test_components_skip_groups_repeats_and_filler(self):
        listed = {"components": [{"name": "Europe", "group": True}, {"name": "API"},
                                 {"name": "API"}, {"name": "Visit www.example.net"}]}
        with mock.patch.object(feeds, "fetch_https_json", return_value=listed):
            self.assertEqual(custom_feeds.components("https://status.example.net"), ["API"])


if __name__ == "__main__":
    unittest.main()
