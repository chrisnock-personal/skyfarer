"""GH #85: Slack and GitLab status readers. Nothing goes to the internet:
the page reads are replaced with fixed JSON."""
import os
import unittest
from unittest import mock

import feeds
import poller

SLACK = next(p for p in feeds.SERVICE_PROVIDERS if p.name == "Slack")
GITLAB = next(p for p in feeds.SERVICE_PROVIDERS if p.name == "GitLab")


def _env(**values):
    return mock.patch.dict(os.environ, values)


SLACK_INCIDENT = {
    "id": "INC123", "title": "Users may see delayed messages", "type": "incident",
    "status": "active", "url": "https://slack-status.com/2026-12-20/INC123",
    "services": ["Calls", "Huddles"],
    "notes": [{"body": "We are investigating.", "date_created": "2026-12-20T10:00:00Z"},
              {"body": "Calls are working again.", "date_created": "2026-12-20T11:00:00Z"}],
    "date_created": "2026-12-20T09:55:00Z", "date_updated": "2026-12-20T11:00:00Z",
}

# Status.io incident, in the documented shape (kb.status.io Public Status API).
# Message state: 100 investigating, 200 identified, 300 monitoring, 400 resolved.
# Message status (impact): 100 operational, 300 degraded performance, and so on.
STATUSIO_INCIDENT = {
    "name": "Authentication Issues", "_id": "61ae3daa9c768905d9f0f6fd",
    "datetime_open": "2026-12-20T10:00:00.000Z",
    "messages": [
        {"details": "Investigating authentication errors.", "state": 100, "status": 300,
         "datetime": "2026-12-20T10:00:20.000Z"},
        {"details": "The issue has been identified.", "state": 200, "status": 300,
         "datetime": "2026-12-20T10:02:00.000Z"},
    ],
    "containers_affected": [{"name": "Virginia", "_id": "5a89ef6740eba40d1c3bb4a7"}],
    "components_affected": [{"name": "Git Operations", "_id": "61ae3d57e3e33c05d23d5249"},
                            {"name": "Pages", "_id": "61ae3d57e3e33c05d23d5250"}],
}


class SlackEntry(unittest.TestCase):
    def test_watched_service_matches_and_maps_fields(self):
        with _env(SLACK_REGIONS="Calls"):
            entry = feeds.slack_entry(SLACK, SLACK_INCIDENT)
        self.assertEqual((entry.provider, entry.region, entry.guid),
                         ("Slack", "Calls", "slack:INC123"))
        self.assertFalse(entry.is_resolved)
        self.assertIn("Calls are working again.", entry.summary)
        self.assertIn("(Affects: Calls, Huddles)", entry.summary)

    def test_unwatched_service_is_skipped(self):
        with _env(SLACK_REGIONS="Workflows"):
            self.assertIsNone(feeds.slack_entry(SLACK, SLACK_INCIDENT))

    def test_star_keeps_everything(self):
        with _env(SLACK_REGIONS="*"):
            self.assertEqual(feeds.slack_entry(SLACK, SLACK_INCIDENT).region, "all")

    def test_fetch_lists_active_incidents_and_closes_nothing_on_failure(self):
        errors = feeds.FeedErrors()
        with _env(SLACK_REGIONS="*"), mock.patch.object(
                feeds, "_get_json", lambda p, u, e: {"status": "ok",
                                                      "active_incidents": [SLACK_INCIDENT]}):
            entries, listed = feeds.fetch_slack_entries(SLACK, errors)
        self.assertEqual((len(entries), listed), (1, {"slack:INC123"}))

        with _env(SLACK_REGIONS="*"), mock.patch.object(
                feeds, "_get_json", lambda p, u, e: e.add(p, "HTTP 503") or None):
            entries, listed = feeds.fetch_slack_entries(SLACK, errors)
        self.assertEqual((entries, listed), ([], None))

    def test_unwatched_page_is_not_read(self):
        with _env(SLACK_REGIONS=""), mock.patch.object(feeds, "_get_json") as get:
            self.assertEqual(feeds.fetch_slack_entries(SLACK, feeds.FeedErrors()), ([], None))
        get.assert_not_called()


class StatusioEntry(unittest.TestCase):
    def test_component_match_maps_documented_fields(self):
        with _env(GITLAB_REGIONS="Pages"):
            entry = feeds.statusio_entry(GITLAB, STATUSIO_INCIDENT)
        self.assertEqual((entry.region, entry.guid), ("Pages", "gitlab:61ae3daa9c768905d9f0f6fd"))
        self.assertEqual(entry.summary,
                         "Identified / Degraded performance: The issue has been identified. "
                         "(Affects: Git Operations, Pages)")
        self.assertEqual(entry.published, "2026-12-20 10:00 UTC")  # datetime_open, not poll time
        self.assertEqual(entry.updated, "2026-12-20 10:02 UTC")    # newest message
        self.assertFalse(entry.is_resolved)

    def test_newest_message_by_date_not_list_order(self):
        shuffled = dict(STATUSIO_INCIDENT, messages=list(reversed(STATUSIO_INCIDENT["messages"])))
        with _env(GITLAB_REGIONS="*"):
            entry = feeds.statusio_entry(GITLAB, shuffled)
        self.assertIn("The issue has been identified.", entry.summary)

    def test_resolved_when_newest_state_is_400(self):
        done = dict(STATUSIO_INCIDENT, messages=STATUSIO_INCIDENT["messages"] + [
            {"details": "Fixed.", "state": 400, "status": 100, "datetime": "2026-12-20T11:00:00.000Z"}])
        with _env(GITLAB_REGIONS="Pages"):
            entry = feeds.statusio_entry(GITLAB, done)
        self.assertTrue(entry.is_resolved)
        self.assertIn("Resolved / Operational: Fixed.", entry.summary)
        self.assertEqual(entry.updated, "2026-12-20 11:00 UTC")

    def test_numeric_codes_do_not_break_and_no_messages_is_not_resolved(self):
        bare = {"name": "Pages down", "_id": "x1", "components_affected": [{"name": "Pages"}]}
        with _env(GITLAB_REGIONS="Pages"):
            entry = feeds.statusio_entry(GITLAB, bare)
        self.assertFalse(entry.is_resolved)
        self.assertEqual(entry.summary, "(Affects: Pages)")

    def test_old_guessed_field_names_are_not_read(self):
        guessed = {"_id": "g", "name": "Slow Git pushes", "status": "resolved",
                   "components": [{"name": "Pages"}], "updates": [{"details": "x", "datetime": "2026-12-20T10:00:00Z"}]}
        with _env(GITLAB_REGIONS="Pages"):
            self.assertIsNone(feeds.statusio_entry(GITLAB, guessed))

    def test_unwatched_component_is_skipped(self):
        with _env(GITLAB_REGIONS="Container Registry"):
            self.assertIsNone(feeds.statusio_entry(GITLAB, STATUSIO_INCIDENT))

    def test_fetch_reads_result_incidents(self):
        body = {"result": {"incidents": [STATUSIO_INCIDENT]}}
        with _env(GITLAB_REGIONS="*"), mock.patch.object(
                feeds, "_get_json", lambda p, u, e: body):
            entries, listed = feeds.fetch_statusio_entries(GITLAB, feeds.FeedErrors())
        self.assertEqual((len(entries), listed), (1, {"gitlab:61ae3daa9c768905d9f0f6fd"}))

    def test_unexpected_shape_closes_nothing(self):
        with _env(GITLAB_REGIONS="*"), mock.patch.object(
                feeds, "_get_json", lambda p, u, e: {"result": {}}):
            self.assertEqual(feeds.fetch_statusio_entries(GITLAB, feeds.FeedErrors()),
                             ([], None))


class SlackClosesUnlisted(unittest.TestCase):
    def test_only_open_slack_incidents_missing_from_the_list_close(self):
        open_recs = {
            "a": {"provider": "Slack", "guid": "slack:GONE", "region": "Calls", "title": "x"},
            "b": {"provider": "Slack", "guid": "slack:INC123", "region": "Calls", "title": "y"},
            "c": {"provider": "GitHub", "guid": "github:9", "region": "API", "title": "z"},
        }
        with mock.patch.object(poller.db, "get_open_guids", return_value=open_recs), \
                mock.patch.object(poller, "_resolve_incident") as resolve:
            n = poller._resolve_unlisted_service(object(), "Slack", {"slack:INC123"},
                                                 feeds.SLACK_STATUS_PAGE, dry_run=False)
        self.assertEqual(n, 1)
        rec, entry = resolve.call_args.args[1], resolve.call_args.args[2]
        self.assertEqual(rec["guid"], "slack:GONE")
        self.assertTrue(entry.is_resolved)


if __name__ == "__main__":
    unittest.main()
