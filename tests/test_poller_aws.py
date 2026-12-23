"""AWS incidents in the poller: events sharing a region are kept apart."""

import importlib.util
import pathlib
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import feeds
import poller

SCRIPT = (pathlib.Path(__file__).resolve().parent.parent
          / "skills" / "cloud-status-check" / "scripts" / "check_status.py")
spec = importlib.util.spec_from_file_location("check_status_copy", SCRIPT)
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)

START = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)


def entry(n, title, resolved=False):
    when = START + timedelta(minutes=n)
    return feeds.FeedEntry(
        provider="AWS", region="us-east-1", guid=f"g{n}", title=title,
        summary="", link="", published="", updated="", is_resolved=resolved,
        published_dt=when, updated_dt=when)


class SameRulesAsTheSkill(unittest.TestCase):
    def test_both_copies_read_titles_alike(self):
        self.assertEqual(feeds.AWS_GENERIC_WORDS, cs.AWS_GENERIC_WORDS)
        self.assertEqual(feeds.AWS_PLACE_WORDS, cs.AWS_PLACE_WORDS)
        for title in ("Service disruption: Amazon S3 elevated error rates",
                      "[RESOLVED] Increased API Gateway latencies (use1-az4)"):
            self.assertEqual(feeds.aws_event_words(title), cs.aws_event_words(title))
        self.assertEqual([p.pattern for p in feeds.RESOLVED_PHRASES],
                         [p.pattern for p in cs.AWS_RESOLVED_PHRASES])

    def test_a_partial_recovery_is_not_a_resolution(self):
        text = "the issue has been resolved for some customers"
        self.assertFalse(any(p.search(text) for p in feeds.RESOLVED_PHRASES))


class Grouping(unittest.TestCase):
    def setUp(self):
        self.rows, self.resolved = {}, []

        def record(conn, e, dry_run):
            self.rows[e.guid] = {
                "id": len(self.rows), "guid": e.guid, "provider": "AWS",
                "region": e.region, "title": e.title,
                "event_words": " ".join(feeds.aws_event_words(e.title))}

        def apply(conn, rec, updates, dry_run):
            if updates[-1].is_resolved:
                self.resolved.append(rec["guid"])

        for patch in (mock.patch.object(poller, "_record_new", record),
                      mock.patch.object(poller, "_apply_updates", apply),
                      mock.patch.object(poller.db, "get_incident",
                                        lambda conn, guid: dict(self.rows[guid]))):
            patch.start()
            self.addCleanup(patch.stop)

    def run_entries(self, *entries):
        return poller._process_grouped(None, "AWS", list(entries), set(), {}, True)

    def test_a_resolved_event_leaves_another_service_open(self):
        created, resolved = self.run_entries(
            entry(1, "Increased error rates: Amazon EC2"),
            entry(2, "Increased error rates: Amazon S3"),
            entry(3, "[RESOLVED] Increased error rates: Amazon S3", True))
        self.assertEqual((created, resolved, self.resolved), (2, 1, ["g2"]))

    def test_a_generic_update_does_not_lose_the_service(self):
        created, resolved = self.run_entries(
            entry(1, "Elevated errors: Amazon S3"),
            entry(2, "Increased error rates"),
            entry(3, "[RESOLVED] Amazon S3 errors", True))
        self.assertEqual((created, resolved), (1, 1))


class Stale(unittest.TestCase):
    def test_only_a_week_without_news_closes_an_aws_incident(self):
        now = datetime.now(timezone.utc)
        rows = {g: {"id": i, "guid": g, "provider": p, "region": "us-east-1",
                    "title": "t", "last_seen": now - timedelta(days=d)}
                for i, (g, p, d) in enumerate(
                    (("old", "AWS", 8), ("new", "AWS", 6), ("azure", "Azure", 30)))}
        with mock.patch.object(poller.db, "get_open_guids", return_value=rows), \
                mock.patch.object(poller, "_resolve_incident") as done:
            self.assertEqual(poller._resolve_stale_aws(None, True), 1)
        self.assertEqual(done.call_args.args[1]["guid"], "old")

    def test_stale_period_is_configurable(self):
        now = datetime.now(timezone.utc)
        rows = {"a": {"guid": "a", "provider": "AWS", "region": "eu-west-2", "title": "t",
                      "last_seen": now - timedelta(days=8)}}
        with mock.patch.dict(os.environ, {"AWS_STALE_DAYS": "14"}):
            feeds.configure()
            with mock.patch.object(poller.db, "get_open_guids", return_value=rows), \
                    mock.patch.object(poller, "_resolve_incident") as done:
                self.assertEqual(poller._resolve_stale_aws(None, True), 0)
        feeds.configure()
        self.assertEqual(feeds.AWS_STALE, timedelta(days=7))

    def test_days_must_be_positive_and_whole(self):
        for good in ("1", " 30 ", "3650"):
            self.assertEqual(feeds.parse_days(good), int(good))
        for bad in ("", "0", "-1", "1.5", "seven", "3651", "\u00b2"):
            self.assertIsNone(feeds.parse_days(bad))


if __name__ == "__main__":
    unittest.main()
