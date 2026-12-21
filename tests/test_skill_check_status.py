"""The cloud-status-check skill's script: feed parsing and exit codes, from
trimmed copies of real payloads. No network."""

import importlib.util
import io
import json
import pathlib
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

SCRIPT = (pathlib.Path(__file__).resolve().parent.parent
          / "skills" / "cloud-status-check" / "scripts" / "check_status.py")
spec = importlib.util.spec_from_file_location("check_status", SCRIPT)
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
SINCE = NOW - timedelta(hours=24)


def rss(*items: str) -> bytes:
    return ("<?xml version='1.0'?><rss version='2.0'><channel><title>t</title>"
            + "".join(items) + "</channel></rss>").encode()


def rss_item(title, description="", date="Wed, 16 Dec 2026 10:00:00 +0000",
             link="https://example.test/i"):
    return (f"<item><title><![CDATA[{title}]]></title>"
            f"<description><![CDATA[{description}]]></description>"
            f"<link>{link}</link><pubDate>{date}</pubDate></item>")


class RegionMatching(unittest.TestCase):
    def test_codes_match_as_whole_words(self):
        self.assertTrue(cs.region_pattern("GRA").search("[GRA11][Compute]"))
        self.assertFalse(cs.region_pattern("GRA").search("upgrade migrated"))
        self.assertFalse(cs.region_pattern("NBG1").search("NBG10"))
        self.assertTrue(cs.region_pattern("fr-par").search("fr-par-2, VPC"))

    def test_azure_names_are_exact(self):
        self.assertFalse(cs.azure_pattern("West US").search("West US 2"))
        self.assertFalse(cs.azure_pattern("Central US").search("South Central US"))
        self.assertTrue(cs.azure_pattern("UK South").search("Storage - UK South"))

    def test_no_regions_means_all(self):
        self.assertEqual(cs.match_regions([], "anything"), ["all"])


class Parsers(unittest.TestCase):
    def test_aws_keeps_window_and_marks_resolved(self):
        raw = rss(
            rss_item("Service is operating normally: [RESOLVED] Increased error rates"),
            rss_item("Informational message: Increased latencies"),
            rss_item("Old event", date="Mon, 01 Dec 2026 10:00:00 +0000"))
        items = cs.parse_aws(raw, "eu-west-2", SINCE, NOW)
        self.assertEqual([i["state"] for i in items], ["resolved", "open"])
        self.assertEqual(items[0]["regions"], ["eu-west-2"])

    def test_aws_groups_updates_until_resolved(self):
        raw = rss(  # newest first, as AWS publishes them
            rss_item("Service is operating normally: [RESOLVED] Elevated errors",
                     date="Wed, 16 Dec 2026 11:00:00 +0000"),
            rss_item("Informational message: Elevated errors",
                     date="Wed, 16 Dec 2026 09:00:00 +0000"))
        items = cs.parse_aws(raw, "us-east-1", SINCE, NOW)
        self.assertEqual([i["state"] for i in items], ["resolved"])
        self.assertEqual(items[0]["started"], "2026-12-16T09:00Z")
        phrase = rss(rss_item("Update: Elevated errors", "The issue has been resolved and "
                              "the service is operating normally."),
                     rss_item("Elevated errors", date="Wed, 16 Dec 2026 08:00:00 +0000"))
        self.assertEqual([i["state"] for i in cs.parse_aws(phrase, "us-east-1", SINCE, NOW)],
                         ["resolved"])

    def test_aws_promise_of_resolution_is_not_resolved(self):
        raw = rss(rss_item("Informational message: Elevated errors",
                           "We will provide an update once the issue has been resolved.",
                           date="Wed, 16 Dec 2026 09:00:00 +0000"))
        items = cs.parse_aws(raw, "us-east-1", SINCE, NOW)
        self.assertEqual([i["state"] for i in items], ["open"])

    def test_aws_partial_resolution_is_not_resolved(self):
        for wording in ("The issue has been resolved for some customers but not all.",
                        "The issue has been resolved, for some customers only."):
            with self.subTest(wording=wording):
                raw = rss(rss_item("Informational message: Elevated errors", wording,
                                   date="Wed, 16 Dec 2026 09:00:00 +0000"))
                items = cs.parse_aws(raw, "us-east-1", SINCE, NOW)
                self.assertEqual([i["state"] for i in items], ["open"])

    def test_aws_resolved_service_does_not_close_other_service(self):
        raw = rss(  # newest first, one feed for the whole region
            rss_item("[RESOLVED] S3 elevated errors",
                     date="Wed, 16 Dec 2026 11:00:00 +0000"),
            rss_item("Informational message: EC2 elevated errors",
                     date="Wed, 16 Dec 2026 09:30:00 +0000"),
            rss_item("Informational message: S3 elevated errors",
                     date="Wed, 16 Dec 2026 09:00:00 +0000"))
        items = cs.parse_aws(raw, "eu-west-2", SINCE, NOW)
        self.assertEqual(sorted(i["state"] for i in items), ["open", "resolved"])
        self.assertTrue(any("EC2" in i["title"] and i["state"] == "open" for i in items))

    def test_aws_reworded_closing_post_closes_the_event(self):
        for opening, closing in (
            ("Informational message: Increased Error Rates",
             "Service is operating normally: [RESOLVED] Increased API Error Rates and Latencies"),
            ("Increased Error Rates", "Service is operating normally"),
        ):
            with self.subTest(opening=opening):
                raw = rss(
                    rss_item(closing, date="Wed, 16 Dec 2026 11:00:00 +0000"),
                    rss_item(opening, date="Wed, 16 Dec 2026 09:00:00 +0000"))
                items = cs.parse_aws(raw, "me-south-1", SINCE, NOW)
                self.assertEqual([i["state"] for i in items], ["resolved"])

    def test_aws_disruption_to_impact_prefix_closes_the_event(self):
        raw = rss(
            rss_item("Service impact: [RESOLVED] Elevated errors",
                     date="Wed, 16 Dec 2026 11:00:00 +0000"),
            rss_item("Service disruption: Elevated errors",
                     date="Wed, 16 Dec 2026 09:00:00 +0000"))
        items = cs.parse_aws(raw, "me-central-1", SINCE, NOW)
        self.assertEqual([i["state"] for i in items], ["resolved"])

    def test_aws_unlisted_service_does_not_close_another_event(self):
        for opening, closing, kept in (
            ("EC2 Connectivity Issues", "[RESOLVED] Cognito Sign-in Errors", "EC2"),
            ("EC2 Connectivity Issues", "[RESOLVED] Amazon MSK broker errors", "EC2"),
            ("Cognito Sign-in Errors", "[RESOLVED] S3 Elevated Errors", "Cognito"),
        ):
            with self.subTest(opening=opening, closing=closing):
                raw = rss(
                    rss_item(closing, date="Wed, 16 Dec 2026 11:00:00 +0000"),
                    rss_item(opening, date="Wed, 16 Dec 2026 09:00:00 +0000"))
                items = cs.parse_aws(raw, "us-east-1", SINCE, NOW)
                self.assertEqual([i["title"] for i in items if i["state"] == "open"],
                                 [opening], items)

    def test_aws_one_shared_word_does_not_close_another_event(self):
        for opening, closing in (
            ("EC2 Connectivity Issues in us-east-1", "[RESOLVED] S3 Elevated Errors in us-east-1"),
            ("EC2 Issues in a single Availability Zone",
             "[RESOLVED] RDS Issues in a single Availability Zone"),
            ("EC2 Issues (use1-az4)", "[RESOLVED] RDS Issues (use1-az4)"),
            ("Operational issue - Amazon EC2 (N. Virginia)",
             "[RESOLVED] Operational issue - AWS Lambda (N. Virginia)"),
            ("Elastic Load Balancing Errors", "[RESOLVED] Elastic Container Service Errors"),
            ("Simple Queue Service Errors", "[RESOLVED] Simple Storage Service Errors"),
            ("Cognito Sign-in Errors", "[RESOLVED] Console Sign-in Errors"),
            ("API Gateway Errors", "[RESOLVED] Storage Gateway Errors"),
            ("Direct Connect Issues", "[RESOLVED] Amazon Connect Issues"),
        ):
            with self.subTest(opening=opening, closing=closing):
                raw = rss(rss_item(closing, date="Wed, 16 Dec 2026 11:00:00 +0000"),
                          rss_item(opening, date="Wed, 16 Dec 2026 09:00:00 +0000"))
                items = cs.parse_aws(raw, "us-east-1", SINCE, NOW)
                self.assertEqual([i["title"] for i in items if i["state"] == "open"],
                                 [opening], items)

    def test_aws_update_does_not_merge_two_services(self):
        raw = rss(
            rss_item("[RESOLVED] Elastic Container Service Errors",
                     date="Wed, 16 Dec 2026 11:00:00 +0000"),
            rss_item("Elastic Container Service Errors", date="Wed, 16 Dec 2026 10:00:00 +0000"),
            rss_item("Elastic Load Balancing Errors", date="Wed, 16 Dec 2026 09:00:00 +0000"))
        items = cs.parse_aws(raw, "us-east-1", SINCE, NOW)
        self.assertEqual([i["title"] for i in items if i["state"] == "open"],
                         ["Elastic Load Balancing Errors"], items)

    def test_aws_same_name_with_more_or_fewer_words_closes_the_event(self):
        for opening, closing in (
            ("EC2 Connectivity Issues", "[RESOLVED] EC2 Connectivity Issues in us-east-1"),
            ("EC2 Instance Launch Failures", "[RESOLVED] Increased EC2 Launch Errors"),
            ("Lambda Invoke Errors", "Service is operating normally: [RESOLVED] Lambda Errors"),
        ):
            with self.subTest(opening=opening, closing=closing):
                raw = rss(rss_item(closing, date="Wed, 16 Dec 2026 11:00:00 +0000"),
                          rss_item(opening, date="Wed, 16 Dec 2026 09:00:00 +0000"))
                items = cs.parse_aws(raw, "us-east-1", SINCE, NOW)
                self.assertEqual([i["state"] for i in items], ["resolved"], items)

    def test_aws_generic_reword_between_updates_keeps_one_event(self):
        raw = rss(
            rss_item("[RESOLVED] Increased API Error Rates",
                     date="Wed, 16 Dec 2026 11:00:00 +0000"),
            rss_item("Increased API Error Rates",
                     date="Wed, 16 Dec 2026 10:00:00 +0000"),
            rss_item("Increased Error Rates",
                     date="Wed, 16 Dec 2026 09:00:00 +0000"))
        items = cs.parse_aws(raw, "us-east-1", SINCE, NOW)
        self.assertEqual([i["state"] for i in items], ["resolved"])

    def test_aws_generic_closing_post_keeps_two_open_events(self):
        raw = rss(
            rss_item("Service is operating normally",
                     date="Wed, 16 Dec 2026 11:00:00 +0000"),
            rss_item("S3 Elevated Errors", date="Wed, 16 Dec 2026 09:30:00 +0000"),
            rss_item("EC2 Connectivity Issues", date="Wed, 16 Dec 2026 09:00:00 +0000"))
        items = cs.parse_aws(raw, "us-east-1", SINCE, NOW)
        self.assertEqual({i["title"] for i in items if i["state"] == "open"},
                         {"EC2 Connectivity Issues", "S3 Elevated Errors"}, items)

    def test_aws_open_events_ignore_the_window(self):
        raw = rss(rss_item("Informational message: Degraded", date="Mon, 14 Dec 2026 10:00:00 +0000"),
                  rss_item("Informational message: Ancient", date="Mon, 01 Dec 2026 10:00:00 +0000"))
        items = cs.parse_aws(raw, "us-east-1", NOW, NOW)  # --hours 0
        self.assertEqual([(i["state"], i["title"]) for i in items],
                         [("open", "Informational message: Degraded")])

    def test_hetzner_html_content(self):
        markup = ("&lt;p&gt;Start: 2026-12-16T08:00:00+00:00&lt;/p&gt;&lt;p&gt;&lt;strong&gt;"
                  "Resolved&lt;/strong&gt; All fine again.&lt;/p&gt;")
        raw = ("<?xml version='1.0'?><feed xmlns='http://www.w3.org/2005/Atom'><title>H</title>"
               "<entry><title>Network fault FSN1</title><updated>2026-12-16T09:00:00Z</updated>"
               f"<content type='html'>{markup}</content></entry></feed>").encode()
        items = cs.parse_hetzner(raw, ["FSN1"], upcoming=False, now=NOW)
        self.assertEqual([i["state"] for i in items], ["resolved"])
        self.assertIn("All fine again", items[0]["summary"])

    def test_azure_filters_region_and_mitigated(self):
        raw = rss(rss_item("Mitigated - Storage in UK South"),
                  rss_item("Networking issue", "Customers in West US 2 may see errors"))
        self.assertEqual([i["state"] for i in cs.parse_azure(raw, ["UK South"])],
                         ["resolved"])
        self.assertEqual(cs.parse_azure(raw, ["West US"]), [])

    def test_gcp_open_and_recently_ended(self):
        raw = json.dumps([
            {"id": "a", "external_desc": "Open one", "begin": "2026-12-16T09:00:00+00:00",
             "uri": "incidents/a", "currently_affected_locations": [{"id": "europe-west2"}],
             "affected_products": [{"title": "Compute Engine"}],
             "most_recent_update": {"text": "Investigating"}},
            {"id": "b", "external_desc": "Ended long ago", "end": "2026-11-01T00:00:00+00:00",
             "previously_affected_locations": [{"id": "europe-west2"}]},
            {"id": "c", "external_desc": "Other region",
             "currently_affected_locations": [{"id": "us-central1"}]},
        ]).encode()
        items = cs.parse_gcp(raw, ["europe-west2"], SINCE)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["state"], "open")
        self.assertEqual(items[0]["link"], "https://status.cloud.google.com/incidents/a")
        self.assertIn("Compute Engine: Investigating", items[0]["summary"])

    def test_ovh_history_gives_only_what_finished_recently(self):
        done = ("<p><small>Dec 15</small><br><strong>Resolved</strong> - fixed</p>"
                "<p><small>Dec 15</small><br><strong>Investigating</strong> - looking</p>")
        live = "<p><small>Dec 16</small><br><strong>Investigating</strong> - looking</p>"
        raw = rss(rss_item("[UK1][Public Cloud] - incident", done),
                  rss_item("[UK1][Public Cloud] - old", done, date="Mon, 01 Dec 2026 10:00:00 +0000"),
                  rss_item("[BHS][Public Cloud] - elsewhere", done),
                  rss_item("[GRA][Storage] - incident", live))
        items = cs.parse_ovh_history(raw, "https://ovh.test", ["GRA", "UK1"], SINCE)
        self.assertEqual([(i["title"], i["state"]) for i in items],
                         [("[UK1][Public Cloud] - incident", "resolved")])

    def test_ovh_summary_gives_old_incidents_and_maintenance(self):
        raw = json.dumps({
            "incidents": [{"id": "p", "name": "[GLOBAL][Databases] - PostgreSQL 18",
                           "status": "identified", "started_at": "2026-03-30T12:36:18Z",
                           "components": [{"name": "GRA"}]}],
            "scheduled_maintenances": [
                {"id": "c", "name": "[GRA][Storage] - Cold Archive", "status": "in_progress",
                 "scheduled_for": "2026-12-02T09:00:00Z"},
                {"id": "f", "name": "[GRA][Compute] - later", "status": "scheduled",
                 "scheduled_for": "2027-01-11T10:00:00Z"}]}).encode()
        items = cs.parse_ovh(raw, "https://ovh.test", ["GRA"], False, NOW)
        self.assertEqual([(i["link"], i["state"], i["maintenance"]) for i in items],
                         [("https://ovh.test/incidents/p", "open", False),
                          ("https://ovh.test/incidents/c", "open", True)])
        items = cs.parse_ovh(raw, "https://ovh.test", ["GRA"], True, NOW)
        self.assertEqual(items[-1]["state"], "upcoming")

    def test_statuspage_matches_components_not_body(self):
        raw = json.dumps({"incidents": [
            {"id": "x", "name": "Block Storage issue", "status": "monitoring",
             "started_at": "2026-12-16T08:00:00Z", "shortlink": "https://stspg.io/x",
             "components": [{"name": "LON1 Block Storage"}],
             "incident_updates": [{"body": "A fix is in. AMS3 unaffected."}]},
            {"id": "y", "name": "Control panel", "status": "investigating",
             "components": [{"name": "Cloud Control Panel"}],
             "incident_updates": [{"body": "Also seen in LON1"}]},
        ]}).encode()
        items = cs.parse_statuspage("DigitalOcean", "https://status.digitalocean.com",
                                    raw, ["LON1"], "incidents", False)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["link"], "https://stspg.io/x")
        self.assertTrue(items[0]["summary"].startswith("monitoring: A fix is in."))

    def test_statuspage_past_scheduled_maintenance_is_not_upcoming(self):
        raw = json.dumps({"scheduled_maintenances": [{
            "id": "m", "name": "Planned network work LON1", "status": "scheduled",
            "scheduled_for": "2026-12-16T11:00:00Z",
            "components": [{"name": "LON1 Block Storage"}],
            "updated_at": "2026-12-16T11:30:00Z"}]}).encode()
        items = cs.parse_statuspage("DigitalOcean", "https://status.digitalocean.com",
                                    raw, ["LON1"], "scheduled_maintenances", True,
                                    now=NOW)
        self.assertEqual([i["state"] for i in items], ["open"])

    def test_hetzner_xhtml_content(self):
        def entry(title, start, words):
            strong = "".join(f"<strong>{w}</strong>" for w in words)
            return (f"<entry><id>https://status.hetzner.com/u/1</id>"
                    f"<updated>2026-12-16T08:08:32+00:00</updated>"
                    f"<link href='https://status.hetzner.com/incident/u'/>"
                    f"<title>{title}</title><category term='Cloud'/>"
                    f"<content type='xhtml'><div xmlns='http://www.w3.org/1999/xhtml'>"
                    f"<p>Start: {start}</p><p>{strong} Work on things.</p></div></content>"
                    f"</entry>")
        raw = ("<?xml version='1.0'?><feed xmlns='http://www.w3.org/2005/Atom'>"
               "<title>Hetzner</title>"
               + entry("Load Balancers: maintenance work FSN1", "2026-12-16T08:00:00+00:00",
                       ["Update", "In_progress"])
               + entry("Maintenance NBG1 next week", "2026-12-20T08:00:00+00:00",
                       ["Planned"])
               + entry("Network fault FSN1", "2026-12-16T09:00:00+00:00",
                       ["Resolved", "Investigating"])
               + "</feed>").encode()
        items = cs.parse_hetzner(raw, ["FSN1"], upcoming=False, now=NOW)
        self.assertEqual([(i["state"], i["maintenance"]) for i in items],
                         [("open", True), ("resolved", False)])
        self.assertTrue(items[0]["summary"].startswith("in progress:"))
        self.assertEqual(len(cs.parse_hetzner(raw, [], upcoming=True, now=NOW)), 3)


class UnreadableFeeds(unittest.TestCase):
    """A feed that changed shape or broke mid-read must read as COULD NOT READ,
    never as an all clear."""

    def check(self, provider, body=None, error=None):
        fetch = mock.Mock(return_value=body, side_effect=error)
        with mock.patch.object(cs, "fetch", fetch):
            return cs.check(provider, ["eu-west-2"], SINCE, NOW, False)

    def test_changed_shapes(self):
        cases = [("digitalocean", b"{}"), ("gcp", b'{"incidents": []}'),
                 ("hetzner", b"<html><body>Status</body></html>"),
                 ("ovh", b"<rss></rss>"), ("aws", b"<html><body>Moved</body></html>")]
        for provider, body in cases:
            with self.subTest(provider=provider):
                result = self.check(provider, body)
                self.assertFalse(result["ok"])
                self.assertIn("unreadable feed", result["error"])

    def test_unexpected_error_is_caught(self):
        import http.client
        result = self.check("azure", error=http.client.IncompleteRead(b"partial"))
        self.assertEqual((result["ok"], result["error"]), (False, "unreadable feed (IncompleteRead)"))

    def test_empty_feeds_are_still_fine(self):
        self.assertTrue(self.check("aws", rss())["ok"])
        self.assertTrue(self.check("digitalocean", b'{"incidents": [], "scheduled_maintenances": []}')["ok"])


class ExitCodes(unittest.TestCase):
    def run_main(self, results):
        with mock.patch.object(cs, "check", side_effect=lambda p, *a: results[p]), \
                redirect_stdout(io.StringIO()) as out:
            code = cs.main(["--provider", *results])
        return code, out.getvalue()

    def result(self, provider, ok=True, items=()):
        return {"provider": cs.NAMES[provider], "ok": ok, "error": None if ok else "HTTP 503",
                "note": None, "items": list(items)}

    def test_codes(self):
        open_item = cs.item("GCP", "Outage", "open", ["all"], "https://x.test")
        self.assertEqual(self.run_main({"gcp": self.result("gcp")})[0], 0)
        self.assertEqual(self.run_main({"gcp": self.result("gcp", items=[open_item])})[0], 1)
        code, out = self.run_main({"gcp": self.result("gcp"),
                                   "azure": self.result("azure", ok=False)})
        self.assertEqual(code, 3)
        self.assertIn("Azure: COULD NOT READ (HTTP 503), status unknown", out)


class PartialReads(unittest.TestCase):
    """One failed feed must not hide what the provider's other feeds say."""

    def run_main(self, fetch, *argv):
        with mock.patch.object(cs, "fetch", side_effect=fetch), \
                redirect_stdout(io.StringIO()) as out:
            code = cs.main(list(argv))
        return code, out.getvalue()

    def test_open_aws_event_shows_when_another_region_fails(self):
        date = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")

        def fetch(url):
            if "eu-west-2" in url:
                raise cs.urllib.error.URLError("down")
            return rss(rss_item("Elevated errors", date=date))
        for regions in (("us-east-1", "eu-west-2"), ("eu-west-2", "us-east-1")):
            code, out = self.run_main(fetch, "--provider", "aws", "--region", *regions)
            self.assertEqual(code, 1)
            self.assertIn("COULD NOT READ (eu-west-2: URLError), status unknown", out)
            self.assertIn("[OPEN] Elevated errors", out)

    def test_open_incident_shows_when_maintenance_feed_fails(self):
        def fetch(url):
            if "maintenances" in url:
                raise TimeoutError
            return json.dumps({"incidents": [
                {"id": "1", "name": "LON1 network", "status": "investigating"}]}).encode()
        code, out = self.run_main(fetch, "--provider", "digitalocean", "--region", "LON1")
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT READ (maintenance: TimeoutError)", out)
        self.assertIn("[OPEN] LON1 network", out)

    def test_ovh_reads_every_page_and_names_the_one_that_fails(self):
        def fetch(url):
            if "web-cloud" in url:
                raise TimeoutError
            if url.endswith(".rss"):
                return rss()
            incidents = [{"id": "v", "name": "[Global] - VPS incident", "status": "identified"}]
            return json.dumps({"incidents": incidents if "bare-metal" in url else [],
                               "scheduled_maintenances": []}).encode()
        code, out = self.run_main(fetch, "--provider", "ovh")
        self.assertEqual(code, 1)
        self.assertIn("VPS incident", out)
        self.assertIn("Web Cloud: TimeoutError", out)

    def test_wrong_region_names_are_pointed_out(self):
        def missing(url):
            raise cs.urllib.error.HTTPError(url, 404, "Not Found", None, io.BytesIO())
        code, out = self.run_main(missing, "--provider", "aws", "--region", "zz-nowhere-9")
        self.assertEqual(code, 3)
        self.assertIn("is zz-nowhere-9 a real AWS region?", out)
        code, out = self.run_main(lambda url: rss(), "--provider", "azure", "--region", "Nowhere")
        self.assertEqual(code, 0)
        self.assertIn("not checked: a mistyped", out)
        code, out = self.run_main(lambda url: rss(), "--provider", "azure")
        self.assertNotIn("mistyped", out)

    def test_reworded_aws_closing_post_is_not_an_open_incident(self):
        def stamp(hours_ago):
            return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime(
                "%a, %d %b %Y %H:%M:%S +0000")
        raw = rss(
            rss_item("Service is operating normally: [RESOLVED] Increased API Error Rates "
                     "and Latencies", date=stamp(0.2)),
            rss_item("Informational message: Increased Error Rates", date=stamp(2)))
        code, out = self.run_main(lambda url: raw, "--provider", "aws", "--region", "me-south-1")
        self.assertEqual(code, 0)
        self.assertNotIn("[OPEN]", out)
        self.assertIn("Summary: 0 incident(s) open", out)

    def test_past_due_maintenance_is_not_all_clear(self):
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fetch(url):
            if "maintenances" in url:
                return json.dumps({"scheduled_maintenances": [{
                    "id": "m", "name": "Planned network work LON1", "status": "scheduled",
                    "scheduled_for": past,
                    "components": [{"name": "LON1 Block Storage"}]}]}).encode()
            return b'{"incidents": []}'
        code, out = self.run_main(fetch, "--provider", "digitalocean", "--region", "LON1")
        self.assertEqual(code, 1)
        self.assertIn("MAINTENANCE OPEN", out)

    def test_named_provider_that_was_skipped_is_not_all_clear(self):
        def fetch(url):
            return rss() if "azure" in url else b"[]"
        self.assertEqual(self.run_main(fetch, "--provider", "aws", "--region", "eu-west2")[0], 3)
        with mock.patch.object(cs, "PROVIDERS", ("aws", "azure", "gcp")):
            self.assertEqual(self.run_main(fetch, "--region", "UK South")[0], 0)

    def test_open_gcp_incident_without_locations_is_kept(self):
        raw = json.dumps([{"external_desc": "Open", "uri": "a"},
                          {"external_desc": "Over", "uri": "b", "end": NOW.isoformat()}]).encode()
        items = cs.parse_gcp(raw, ["europe-west2"], SINCE)
        self.assertEqual([(i["title"], i["regions"]) for i in items], [("Open", ["not stated"])])


if __name__ == "__main__":
    unittest.main()
