"""Retention for poll_log, notifications and resolved incidents (issue #54).

Needs a PostgreSQL test database: set SKYFARER_TEST_DATABASE_URL. It is cleared
of skyfarer tables before the run, so use a throwaway database.
"""

import json
import os
import secrets
import sys
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

TEST_URL = os.getenv("SKYFARER_TEST_DATABASE_URL")
if TEST_URL:
    os.environ["DATABASE_URL"] = TEST_URL
    import psycopg2
    import db
    import retention

NOW = datetime.now(timezone.utc)


def ago(days):
    return NOW - timedelta(days=days)


@unittest.skipUnless(TEST_URL, "SKYFARER_TEST_DATABASE_URL is not set")
class RetentionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        conn = psycopg2.connect(TEST_URL)
        with conn.cursor() as cur:
            cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        conn.commit()
        conn.close()
        db.DATABASE_URL = TEST_URL  # db may have been imported earlier with another URL
        db.init_schema()

    def setUp(self):
        self.conn = psycopg2.connect(TEST_URL)
        with self.conn.cursor() as cur:
            cur.execute("TRUNCATE poll_log, incidents, notifications, held_alerts, incident_updates RESTART IDENTITY CASCADE")
        self.conn.commit()
        self.env = {"SKYFARER_LOG_MAX_DAYS": "30", "SKYFARER_LOG_MAX_MB": "200",
                    "SKYFARER_SAVED_MAX_DAYS": "365", "SKYFARER_SAVED_MAX_MB": "2048"}
        self._old = dict(os.environ)
        os.environ.update(self.env)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old)
        self.conn.close()

    def cur(self):
        return self.conn.cursor()

    def poll(self, days, error=None):
        with self.cur() as c:
            c.execute("INSERT INTO poll_log (polled_at, error) VALUES (%s, %s) RETURNING id",
                      (ago(days), error))
            return c.fetchone()[0]

    def incident(self, n, state="resolved", resolved_days=None):
        with self.cur() as c:
            c.execute("""INSERT INTO incidents (guid, provider, region, title, state, resolved_at)
                         VALUES (%s, 'AWS', 'eu', %s, %s, %s) RETURNING id""",
                      (f"g{n}", f"t{n}", state, ago(resolved_days) if resolved_days is not None else None))
            return c.fetchone()[0]

    def notif(self, incident_id, status, days, n=0):
        with self.cur() as c:
            c.execute("""INSERT INTO notifications (incident_id, channel, event, payload, status, created_at)
                         VALUES (%s, 'email', 'resolved', %s, %s, %s) RETURNING id""",
                      (incident_id, json.dumps({"n": n, "pad": secrets.token_hex(1000)}), status, ago(days)))
            return c.fetchone()[0]

    def count(self, table):
        with self.cur() as c:
            c.execute(f"SELECT count(*) FROM {table}")
            return c.fetchone()[0]

    def cull(self, feed_guids=frozenset()):
        out = retention.cull(self.conn, feed_guids=set(feed_guids))
        self.conn.commit()
        return out

    def test_poll_log_age_limit(self):
        old = self.poll(40)
        self.poll(5)
        self.cull()
        with self.cur() as c:
            c.execute("SELECT id FROM poll_log")
            ids = [r[0] for r in c.fetchall()]
        self.assertNotIn(old, ids)
        self.assertEqual(len(ids), 1)

    def test_poll_log_size_cap_removes_oldest_and_keeps_newest(self):
        os.environ["SKYFARER_LOG_MAX_MB"] = "0.5"
        # Random hex does not compress: each row is about 300 KB stored, 900 KB total.
        for d in (3, 2, 1):
            self.poll(d, error=secrets.token_hex(300_000))
        self.cull()
        with self.cur() as c:
            c.execute("SELECT polled_at FROM poll_log ORDER BY polled_at")
            rows = c.fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0].date(), ago(1).date())

    def test_finished_notifications_age_out_pending_kept(self):
        inc = self.incident(1, state="open")
        old_sent = self.notif(inc, "sent", 400, 1)
        old_pending = self.notif(inc, "pending", 400, 2)
        recent_sent = self.notif(inc, "sent", 5, 3)
        self.cull()
        with self.cur() as c:
            c.execute("SELECT id FROM notifications")
            ids = {r[0] for r in c.fetchall()}
        self.assertNotIn(old_sent, ids)
        self.assertIn(old_pending, ids)
        self.assertIn(recent_sent, ids)

    def test_resolved_incident_past_a_year_removed_with_children(self):
        old = self.incident(1, resolved_days=400)
        with self.cur() as c:
            c.execute("INSERT INTO incident_updates (incident_id, guid, title) VALUES (%s, 'u1', 'x')", (old,))
        self.notif(old, "sent", 2, 9)
        self.cull()
        self.assertEqual(self.count("incidents"), 0)
        self.assertEqual(self.count("incident_updates"), 0)
        self.assertEqual(self.count("notifications"), 0)

    def test_resolved_incident_still_in_feed_is_kept(self):
        old = self.incident(1, resolved_days=400)
        with self.cur() as c:
            c.execute("INSERT INTO incident_updates (incident_id, guid, title) VALUES (%s, 'u1', 'x')", (old,))
        self.cull(feed_guids={"g1"})
        self.assertEqual(self.count("incidents"), 1)
        self.assertEqual(self.count("incident_updates"), 1)

    def test_resolved_incident_with_update_still_in_feed_is_kept(self):
        old = self.incident(1, resolved_days=400)
        with self.cur() as c:
            c.execute("INSERT INTO incident_updates (incident_id, guid, title) VALUES (%s, 'u1', 'x')", (old,))
        self.cull(feed_guids={"u1"})
        self.assertEqual(self.count("incidents"), 1)

    def test_no_complete_feed_read_keeps_resolved_incidents(self):
        self.incident(1, resolved_days=400)
        self.cull(feed_guids=None)
        self.assertEqual(self.count("incidents"), 1)

    def test_open_incident_and_one_with_pending_notification_kept(self):
        open_inc = self.incident(1, state="open")
        held = self.incident(2, resolved_days=400)
        self.notif(held, "pending", 400, 5)
        resolved_old = self.incident(3, resolved_days=400)
        self.cull()
        with self.cur() as c:
            c.execute("SELECT id FROM incidents")
            ids = {r[0] for r in c.fetchall()}
        self.assertIn(open_inc, ids)
        self.assertIn(held, ids)
        self.assertNotIn(resolved_old, ids)

    def test_notification_size_cap_keeps_newest(self):
        inc = self.incident(1, state="open")
        for i in range(4):
            self.notif(inc, "sent", 10 - i, i)  # i=3 is newest
        os.environ["SKYFARER_SAVED_MAX_MB"] = "0.001"
        newest_before = self.notif(inc, "sent", 0, 99)
        self.cull()
        with self.cur() as c:
            c.execute("SELECT id FROM notifications")
            ids = {r[0] for r in c.fetchall()}
        self.assertEqual(ids, {newest_before})

    def test_zero_turns_limits_off(self):
        for k in list(os.environ):
            if k.startswith("SKYFARER_"):
                os.environ[k] = "0"
        self.poll(400)
        inc = self.incident(1, resolved_days=900)
        self.notif(inc, "sent", 900, 1)
        self.cull()
        self.assertEqual(self.count("poll_log"), 1)
        self.assertEqual(self.count("incidents"), 1)
        self.assertEqual(self.count("notifications"), 1)

    def test_limits_defaults(self):
        for k in list(os.environ):
            if k.startswith("SKYFARER_") and k.endswith(("DAYS", "MB")):
                del os.environ[k]
        lim = retention.limits()
        self.assertEqual(lim["log_days"], 30)
        self.assertEqual(lim["log_bytes"], 200 * 1024 * 1024)
        self.assertEqual(lim["saved_days"], 365)
        self.assertEqual(lim["saved_bytes"], 2048 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
