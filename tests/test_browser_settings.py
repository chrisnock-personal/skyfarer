"""GH #51: real-browser checks for every Settings page and for what a viewer
sees. The dashboard runs as its own process over HTTPS against a temporary
Postgres database, created for the run and dropped afterwards.

Needs Playwright with Chromium, and SKYFARER_TEST_DATABASE_URL pointing at a
Postgres server whose user may create databases. Without them the tests are
skipped; with SKYFARER_REQUIRE_BROWSER=1 they fail instead.
Run with: python -m unittest tests.test_browser_settings"""
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, urlunsplit
from urllib.request import urlopen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMIN_EMAIL = "admin@example.com"
VIEWER_EMAIL = "viewer@example.com"
PASSWORD = "sample-password-123"


def quiet_window():
    """A quiet window from an hour ago to an hour from now (UTC).

    The window always covers the current time, so "Active now" holds at any
    time of day, including around midnight."""
    now = datetime.now(timezone.utc)
    return ((now - timedelta(hours=1)).strftime("%H:%M"),
            (now + timedelta(hours=1)).strftime("%H:%M"))
PAGES = {
    "providers": "Providers and regions",
    "channels": "Channels",
    "sla": "SLA targets",
    "sso": "Single sign-on",
    "tls": "TLS certificate",
    "tokens": "API tokens",
    "users": "Users and access",
}


def _unavailable(reason):
    if os.getenv("SKYFARER_REQUIRE_BROWSER") == "1":
        raise AssertionError(reason)
    raise unittest.SkipTest(reason)


def _sample_feed():
    stamp = "2026-01-01T00:00:00Z"
    return {
        "/api/v2/incidents.json": {"page": {"name": "Example Cloud"}, "incidents": [{
            "id": "sample1", "name": "Sample API errors", "status": "investigating",
            "created_at": stamp, "updated_at": stamp, "components": [{"name": "API"}],
            "incident_updates": [{"body": "Sample update."}]}]},
        "/api/v2/components.json": {"components": [
            {"name": "API"}, {"name": "Dashboard"},
            {"name": "A sample component with a long name that has to wrap on a phone"}]},
        "/api/v2/scheduled-maintenances.json": {"scheduled_maintenances": []},
    }


def _start_feed(work):
    """A sample status page over HTTPS: (server, its address, its certificate)."""
    cert, key = os.path.join(work, "feed.crt"), os.path.join(work, "feed.key")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", key, "-out", cert], check=True, capture_output=True)

    class Feed(BaseHTTPRequestHandler):
        def do_GET(self):
            body = _sample_feed().get(self.path)
            self.send_response(200 if body else 404)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Feed)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"https://127.0.0.1:{server.server_port}", cert


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class SettingsAndViewer(unittest.TestCase):
    """One fresh database, dashboard and browser for each test."""

    def setUp(self):
        server_url = os.getenv("SKYFARER_TEST_DATABASE_URL")
        if not server_url:
            _unavailable("SKYFARER_TEST_DATABASE_URL is not set")
        try:
            import psycopg2
            from playwright.sync_api import expect, sync_playwright
        except ImportError as exc:
            _unavailable(f"{exc.name} is not installed")
        self.expect = expect

        name = f"skyfarer_browser_{uuid.uuid4().hex[:12]}"

        def admin_sql(statement):
            conn = psycopg2.connect(server_url)
            try:
                conn.autocommit = True
                with conn.cursor() as cur:
                    cur.execute(statement)
            finally:
                conn.close()

        admin_sql(f"CREATE DATABASE {name}")
        self.addCleanup(admin_sql, f"DROP DATABASE {name} WITH (FORCE)")

        work = tempfile.mkdtemp(prefix="skyfarer-browser-")
        self.addCleanup(shutil.rmtree, work, True)
        port = _free_port()
        self.base = f"https://127.0.0.1:{port}"
        # Only what the app needs, so no provider or channel settings leak in
        # from the machine running the test.
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "SYSTEMROOT") if k in os.environ}
        env.update(
            DATABASE_URL=urlunsplit(urlsplit(server_url)._replace(path=f"/{name}")),
            SKYFARER_SECRET_KEY="sample-secret-key-for-tests-only",
            SKYFARER_CERT_DIR=work,
            SKYFARER_BOOTSTRAP_ADMIN_NAME="Sample Admin",
            SKYFARER_BOOTSTRAP_ADMIN_EMAIL=ADMIN_EMAIL,
            SKYFARER_BOOTSTRAP_ADMIN_PASSWORD=PASSWORD,
            DASHBOARD_PORT=str(port),
        )
        if "added_feed" in self._testMethodName:
            feed, self.feed_url, cert = _start_feed(work)
            self.addCleanup(feed.server_close)
            self.addCleanup(feed.shutdown)
            env["REQUESTS_CA_BUNDLE"] = cert  # so the app trusts the sample page
        self.env = env
        log_path = os.path.join(work, "dashboard.log")
        with open(log_path, "wb") as log:
            server = subprocess.Popen([sys.executable, "dashboard.py"], cwd=ROOT, env=env,
                                      stdout=log, stderr=subprocess.STDOUT)

        def stop():
            server.terminate()
            server.wait(timeout=10)

        self.addCleanup(stop)
        self._wait_for(server, log_path)

        playwright = sync_playwright().start()
        self.addCleanup(playwright.stop)
        try:
            self.browser = playwright.chromium.launch()
        except Exception as exc:  # Chromium not installed
            _unavailable(f"Chromium did not start: {exc}")
        self.addCleanup(self.browser.close)
        self.problems = []

    def tearDown(self):
        self.assertEqual(self.problems, [], "the pages reported errors")

    def _wait_for(self, server, log_path):
        context = ssl._create_unverified_context()  # self-signed, made by the app
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and server.poll() is None:
            try:
                with urlopen(f"{self.base}/healthz", timeout=2, context=context):
                    return
            except OSError:
                time.sleep(0.2)
        with open(log_path, errors="replace") as log:
            self.fail(f"the dashboard did not start:\n{log.read()[-3000:]}")

    def _page(self):
        context = self.browser.new_context(ignore_https_errors=True, base_url=self.base)
        context.set_default_timeout(10000)
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda exc: self.problems.append(f"{page.url}: {exc}"))
        page.on("console", lambda msg: msg.type == "error"
                and self.problems.append(f"{page.url}: {msg.text}"))
        return page

    def _sign_in(self, page, email):
        page.goto("/login")
        page.locator("input[name=email]").fill(email)
        page.locator("input[name=password]").fill(PASSWORD)
        page.locator("input[name=password]").press("Enter")
        # Shown at every width. "Sign out" is inside the closed Menu on a phone.
        self.expect(page.get_by_text(re.compile("^Watching "))).to_be_visible()

    def _open(self, page, slug):
        response = page.goto(f"/settings/{slug}")
        self.assertEqual(response.status, 200, slug)
        self.expect(page.get_by_role("heading", level=1)).to_have_text(PAGES[slug])

    def _click(self, page, name):
        page.get_by_role("button", name=name, exact=True).click()

    def _saved(self, page):
        self.expect(page.get_by_text(re.compile(r"Saved \d+ changes?\.")).first).to_be_visible()

    def test_added_feed(self):
        self._added_feed(1100)

    def test_added_feed_on_a_phone(self):
        self._added_feed(390)

    def test_added_feed_on_a_small_phone(self):
        self._added_feed(360)

    def _poll_added_feeds(self):
        """One real poll, of the added feeds only: nothing goes to the internet."""
        code = ("import feeds, poller, providers, settings\n"
                "settings.apply()\n"
                "providers.discover = lambda: ({}, {}, set())\n"
                "poller.fetch_all = lambda errors: ([e for f in feeds.CUSTOM "
                "for e in feeds.fetch_statuspage_entries(f, errors)], None, None, {})\n"
                "poller.poll_once()\n")
        done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=self.env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])

    def _fits(self, page, width, name):
        page.wait_for_function("document.documentElement !== null")
        overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow, 0, f"sideways scroll at {width}px")
        if os.getenv("SHOTS"):
            page.screenshot(path=os.path.join(os.environ["SHOTS"], f"{name}-{width}.png"),
                            full_page=True)

    def _added_feed(self, width):
        expect = self.expect
        page = self._page()
        page.set_viewport_size({"width": width, "height": 800})
        self._sign_in(page, ADMIN_EMAIL)
        self._open(page, "providers")

        adding = page.get_by_role("region", name="Add a provider")
        result = adding.get_by_role("status")
        adding.get_by_label("Feed address").fill(f"{self.feed_url}/nothing-here")
        adding.get_by_label("Feed address").press("Tab")
        expect(result).to_contain_text("No feed at this address")
        adding.get_by_label("Feed address").fill(f"{self.feed_url}/api/v2/status.json")
        adding.get_by_label("Feed address").press("Tab")
        expect(result).to_have_text("Feed found")
        # Typing a new address isn't a change to save.
        expect(page.locator("[data-savebar]")).not_to_contain_text("Unsaved")
        self._fits(page, width, "adding")
        adding.get_by_role("button", name="Add", exact=True).click()
        expect(page.get_by_text("Example Cloud added")).to_be_visible()

        card = page.get_by_role("region", name="Example Cloud", exact=True)
        expect(card.get_by_text("Not read yet")).to_be_visible()
        expect(card.get_by_role("checkbox", name="API", exact=True)).to_be_checked()
        card.get_by_text("Dashboard", exact=True).click()
        card.get_by_label("Name", exact=True).fill("Sample Cloud")
        self._click(page, "Save changes")
        self._saved(page)
        card = page.get_by_role("region", name="Sample Cloud", exact=True)
        expect(card.get_by_role("checkbox", name="Dashboard")).not_to_be_checked()
        expect(card.get_by_role("checkbox", name="API", exact=True)).to_be_checked()

        self._poll_added_feeds()
        self._open(page, "providers")
        expect(card.get_by_text("Feed OK")).to_be_visible()
        self._fits(page, width, "added")
        page.goto("/")
        expect(page.get_by_text("Sample API errors").first).to_be_visible()
        self._fits(page, width, "dashboard")

        # A rename takes the open incident with it.
        self._open(page, "providers")
        card.get_by_label("Name", exact=True).fill("Demo Cloud")
        self._click(page, "Save changes")
        self._saved(page)
        page.goto("/?provider=Demo+Cloud")
        expect(page.get_by_text("Sample API errors").first).to_be_visible()

        self._open(page, "providers")
        page.once("dialog", lambda dialog: dialog.accept())
        page.get_by_role("region", name="Demo Cloud", exact=True) \
            .get_by_role("button", name="Remove").click()
        expect(page.get_by_text("Demo Cloud removed.")).to_be_visible()
        expect(page.get_by_role("region", name="Demo Cloud", exact=True)).to_have_count(0)
        self._fits(page, width, "removed")

    def test_quiet_hours_and_mute(self):
        self._quiet_hours_and_mute(1100)

    def test_quiet_hours_and_mute_on_a_phone(self):
        self._quiet_hours_and_mute(390)

    def _quiet_hours_and_mute(self, width):
        expect = self.expect
        page = self._page()
        page.set_viewport_size({"width": width, "height": 800})
        self._sign_in(page, ADMIN_EMAIL)
        # The Menu button only shows in the phone layout.
        expect(page.get_by_text("Menu", exact=True)).to_be_visible(visible=width == 390)
        self._open(page, "channels")
        card = page.get_by_role("region", name="Pause paging")
        start, end = quiet_window()
        card.get_by_label("Quiet from").fill(start)
        card.get_by_label("Quiet to").fill(end)
        card.get_by_role("button", name="Save").click()
        expect(page.get_by_text("Quiet hours saved.")).to_be_visible()
        expect(card.get_by_label("Quiet from")).to_have_value(start)
        expect(card.get_by_text("Active now")).to_be_visible()

        card.get_by_label("Provider to mute").select_option("DigitalOcean")
        card.get_by_role("button", name="Mute", exact=True).click()
        expect(card.get_by_text("DigitalOcean is muted until")).to_be_visible()
        card.get_by_role("button", name="Unmute DigitalOcean").click()
        expect(card.get_by_text("DigitalOcean is muted until")).to_have_count(0)

        card.get_by_label("Quiet from").fill("")
        card.get_by_label("Quiet to").fill("")
        card.get_by_role("button", name="Save").click()
        expect(card.get_by_text("Active now")).to_have_count(0)
        page.wait_for_function("document.documentElement !== null")
        overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow, 0, f"sideways scroll at {width}px")

    def test_channel_quiet_hours(self):
        self._channel_quiet_hours(1100)

    def test_channel_quiet_hours_on_a_phone(self):
        self._channel_quiet_hours(390)

    def _channel_quiet_hours(self, width):
        expect = self.expect
        page = self._page()
        page.set_viewport_size({"width": width, "height": 800})
        self._sign_in(page, ADMIN_EMAIL)
        pause = page.get_by_role("region", name="Pause paging")

        # An alert channel: saved, shown as paused, then removed.
        page.goto("/settings/channels?open=pagerduty")
        card = page.locator("#ch-pagerduty")
        start, end = quiet_window()
        card.get_by_label("Channel quiet from").fill(start)
        card.get_by_role("button", name="Save", exact=True).click()
        expect(card.get_by_text("Quiet hours need two different times")).to_be_visible()
        card.get_by_label("Channel quiet from").fill(start)
        card.get_by_label("Channel quiet to").fill(end)
        card.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text(f"PagerDuty quiet hours set to {start} to {end}")).to_be_visible()
        expect(card.get_by_label("Channel quiet to")).to_have_value(end)
        expect(pause.get_by_text(f"PagerDuty has its own quiet hours, {start} to {end}")).to_be_visible()
        expect(pause.get_by_text("Active now")).to_be_visible()
        page.wait_for_function("document.documentElement !== null")
        overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow, 0, f"sideways scroll at {width}px")
        card.get_by_label("Channel quiet from").fill("")
        card.get_by_label("Channel quiet to").fill("")
        card.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text("PagerDuty quiet hours turned off.")).to_be_visible()
        expect(pause.get_by_text("has its own quiet hours")).to_have_count(0)

        # A webhook can have them from the start.
        page.goto("/settings/channels?open=new")
        new = page.locator("#ch-new")
        new.locator("input[name=name]").fill("Sample hook")
        new.locator("input[name=url]").fill("https://hooks.example.com/sample")
        new.get_by_label("Channel quiet from").fill("22:00")
        new.get_by_label("Channel quiet to").fill("07:00")
        new.get_by_role("button", name="Add webhook").click()
        expect(pause.get_by_text("Sample hook has its own quiet hours, 22:00 to 07:00")).to_be_visible()

        # Ticket channels always record, so they have no quiet hours.
        page.goto("/settings/channels?open=zendesk")
        expect(page.locator("#ch-zendesk").get_by_role("button", name="Save", exact=True)).to_be_visible()
        expect(page.locator("#ch-zendesk").get_by_label("Channel quiet from")).to_have_count(0)

    def test_new_status_page_providers(self):
        self._new_providers(1100)

    def test_new_status_page_providers_on_a_phone(self):
        self._new_providers(390)

    def test_new_status_page_providers_on_a_small_phone(self):
        self._new_providers(360)

    def _new_providers(self, width):
        expect = self.expect
        page = self._page()
        page.set_viewport_size({"width": width, "height": 800})
        self._sign_in(page, ADMIN_EMAIL)

        def fits(where):
            overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
            self.assertLessEqual(overflow, 0, f"sideways scroll on {where} at {width}px")

        page.goto("/settings/providers")
        for name in ("GitHub", "Atlassian", "Discord", "Render", "Netlify"):
            expect(page.locator(f"#p-{name.upper()}_REGIONS")).to_have_text(name)
        fits("providers")
        card = page.locator("section.provider-card", has=page.locator("#p-GITHUB_REGIONS"))
        card.locator("[data-sugg='Actions']").click()
        card.get_by_label("Add a region to GitHub").fill("Pages")
        card.get_by_role("button", name="Add", exact=True).click()
        self._click(page, "Save changes")
        self._saved(page)
        expect(card.locator("input[data-store]")).to_have_value("Actions,Pages")
        if os.getenv("SHOTS"):
            card.screenshot(path=f"{os.environ['SHOTS']}/github-{width}.png")
        page.goto("/")
        expect(page.get_by_text("GitHub").first).to_be_attached()
        fits("overview")
        if os.getenv("SHOTS"):
            page.screenshot(path=f"{os.environ['SHOTS']}/overview-{width}.png", full_page=True)

    def test_calendar_feed(self):
        self._calendar_feed(1100)

    def test_calendar_feed_on_a_phone(self):
        self._calendar_feed(390)

    def test_calendar_feed_on_a_small_phone(self):
        self._calendar_feed(360)

    def _calendar_feed(self, width):
        """#52: create a calendar link (shown once), read it, refuse a wrong link,
        refuse it at the API, revoke it, and check the Tokens table fits."""
        expect = self.expect
        page = self._page()
        page.set_viewport_size({"width": width, "height": 800})
        self._sign_in(page, ADMIN_EMAIL)

        def fits(where):
            overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
            self.assertLessEqual(overflow, 0, f"sideways scroll on {where} at {width}px")
        page.goto("/settings/tokens")
        page.locator("#t-name").fill("CI")
        page.get_by_role("button", name="Create token").click()
        expect(page.locator("#token-value")).to_be_visible()
        page.goto("/settings/tokens")
        # The last column of the Tokens table must be on screen, not scrolled away.
        revoke = page.locator(".tokens-table").get_by_role("button", name="Revoke").first
        box = revoke.bounding_box()
        self.assertIsNotNone(box)
        self.assertLessEqual(box["x"] + box["width"], width, f"Revoke clipped at {width}px")
        fits("tokens")

        page.locator("#cal-name").fill("Phone")
        page.get_by_role("button", name="Create feed").click()
        link = page.locator("#cal-link")
        expect(link).to_be_visible()
        url = link.inner_text().strip()
        self.assertRegex(url, r"/calendar/cal_[A-Za-z0-9_-]+\.ics$")
        fits("calendar link shown")

        feed = page.request.get(url)
        self.assertEqual(feed.status, 200)
        self.assertIn("text/calendar", feed.headers["content-type"])
        self.assertIn("BEGIN:VCALENDAR", feed.text())
        self.assertNotIn("sk_live_", feed.text())

        wrong = url.rsplit("/", 1)[0] + "/cal_" + "x" * 43 + ".ics"
        self.assertEqual(page.request.get(wrong).status, 404)
        self.assertEqual(page.request.get(url.replace(".ics", "")).status, 404)

        site = url.split("/calendar/")[0]
        token = url.rsplit("/", 1)[1][:-len(".ics")]
        api = page.request.get(site + "/api/v1/status", headers={"Authorization": "Bearer " + token})
        self.assertIn(api.status, (401, 403), "a calendar link must not work as an API token")

        page.goto("/settings/tokens")
        feed_row = page.locator(".cal-row", has_text="Phone")
        feed_row.get_by_role("button", name="Revoke").click()
        expect(page.locator(".cal-row", has_text="Phone").get_by_text("Revoked")).to_be_visible()
        self.assertEqual(page.request.get(url).status, 404, "a revoked link must stop at once")
        fits("tokens after revoking")

    def test_catalogue(self):
        self._catalogue(1100)

    def test_catalogue_on_a_phone(self):
        self._catalogue(390)

    def test_catalogue_on_a_small_phone(self):
        self._catalogue(360)

    def _catalogue(self, width):
        expect = self.expect
        page = self._page()
        page.set_viewport_size({"width": width, "height": 800})
        self._sign_in(page, ADMIN_EMAIL)
        page.goto("/settings/providers")


        def fits(where):
            overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
            self.assertLessEqual(overflow, 0, f"sideways scroll on {where} at {width}px")
        sheet = page.locator("#catalogue-sheet")
        visible = sheet.locator(".cat-row:visible")
        expect(sheet).to_be_hidden()
        page.get_by_role("button", name="Built-in catalogue").click()
        expect(sheet).to_be_visible()
        self.assertEqual(sheet.locator(".cat-row").count(), 26)
        expect(visible).to_have_count(26)
        fits("catalogue")
        page.get_by_label("Search").fill("docker")
        expect(visible).to_have_count(1)
        expect(visible.first).to_contain_text("Docker")
        page.get_by_label("Search").fill("")
        sheet.get_by_role("button", name="Data", exact=True).click()
        expect(visible).to_have_count(7)
        sheet.get_by_role("button", name="All", exact=True).click()
        expect(visible).to_have_count(26)
        page.get_by_label("Search").fill("zzz-no-such-service")
        expect(visible).to_have_count(0)
        expect(sheet.locator("[data-cat-empty]")).to_be_visible()
        page.get_by_label("Search").fill("")
        self.assertIn("Add", sheet.locator("form[action$='/settings/providers/feeds'] button").first.inner_text())
        sheet.get_by_role("button", name="Close", exact=True).click()
        expect(sheet).to_be_hidden()
        fits("providers after closing the catalogue")
        if os.getenv("SHOTS"):
            page.get_by_role("button", name="Built-in catalogue").click()
            page.screenshot(path=f"{os.environ['SHOTS']}/catalogue-{width}.png")

    def test_email_channel(self):
        self._email_channel(1100)

    def test_email_channel_on_a_phone(self):
        self._email_channel(390)

    def test_email_channel_on_a_small_phone(self):
        self._email_channel(360)

    def _email_channel(self, width):
        expect = self.expect
        page = self._page()
        page.set_viewport_size({"width": width, "height": 800})
        self._sign_in(page, ADMIN_EMAIL)
        page.goto("/settings/channels?open=email")
        card = page.locator("#ch-email")

        def fits():
            overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
            self.assertLessEqual(overflow, 0, f"sideways scroll at {width}px")

        card.get_by_label("SMTP host").fill("smtp.invalid")
        card.get_by_role("button", name="Save", exact=True).click()
        expect(card.get_by_text("Email needs an SMTP host, a sender address")).to_be_visible()
        fits()
        card.get_by_label("Sender").fill("alerts@example.com")
        card.get_by_label("Recipients").fill("ops@example.com, oncall@example.com")
        card.get_by_label("Port and security").select_option("465-tls")
        card.locator("input[name=EMAIL_SMTP_PASSWORD]").fill("sample-smtp-password")
        card.get_by_role("button", name="Save", exact=True).click()
        self._saved(page)
        expect(card.get_by_text("smtp.invalid · 2 recipients")).to_be_visible()
        expect(card.get_by_label("Port and security")).to_have_value("465-tls")
        expect(card.locator("summary[aria-label^='Password: stored']")).to_be_visible()
        self.assertNotIn("sample-smtp-password", page.content())
        expect(card.get_by_label("Channel quiet from")).to_be_visible()
        fits()
        if os.getenv("SHOTS"):
            card.screenshot(path=f"{os.environ['SHOTS']}/email-{width}.png")

        card.get_by_role("button", name="Send a test", exact=True).click()
        expect(card.get_by_text("The test failed: could not reach the server")).to_be_visible()
        fits()

        # The stored password is not sent to a different server.
        card.get_by_label("SMTP host").fill("mail.example.net")
        card.get_by_role("button", name="Save", exact=True).click()
        expect(card.get_by_text("must be entered again")).to_be_visible()

    def test_admin_saves_on_every_settings_page(self):
        expect = self.expect
        page = self._page()
        self._sign_in(page, ADMIN_EMAIL)
        page.get_by_role("link", name="Settings", exact=True).click()
        expect(page.get_by_role("heading", level=1)).to_have_text(PAGES["providers"])
        for slug in PAGES:
            self._open(page, slug)

        # Providers: add a region and a keyword, and see them after a reload.
        self._open(page, "providers")
        region = page.get_by_role("textbox", name=re.compile("^Add a region to ")).first
        region_name = region.get_attribute("aria-label")
        region.fill("sample-region-1")
        region.press("Enter")
        self._click(page, "Save changes")
        self._saved(page)
        page.reload()
        box = page.locator("[data-tags]", has=page.get_by_role("textbox", name=region_name))
        expect(box.locator('[data-value="sample-region-1"]')).to_be_visible()

        # Channels: alert rules, a channel's secrets and its on/off switch.
        self._open(page, "channels")
        page.locator("#age").fill("12")
        self._click(page, "Save rules")
        self._saved(page)
        expect(page.locator("#age")).to_have_value("12")
        page.goto("/settings/channels?open=pushover")
        card = page.locator("#ch-pushover")
        card.locator("input[name=PUSHOVER_TOKEN]").fill("sample-token")
        card.locator("input[name=PUSHOVER_USER]").fill("sample-user")
        card.get_by_role("button", name="Save", exact=True).click()
        self._saved(page)
        expect(card.get_by_text("Stored").first).to_be_visible()
        self.assertNotIn("sample-token", page.content())
        card.get_by_role("button", name=re.compile("^Turn (on|off) Pushover$")).click()
        expect(page.get_by_text(re.compile("Pushover switched (on|off)"))).to_be_visible()

        # Webhooks: add, then delete.
        page.goto("/settings/channels?open=new")
        new = page.locator("#ch-new")
        new.locator("input[name=name]").fill("Sample hook")
        new.locator("input[name=url]").fill("https://hooks.example.com/sample")
        new.get_by_role("button", name="Add webhook").click()
        expect(page.get_by_text("Webhook 'Sample hook' added.")).to_be_visible()
        hook = page.get_by_role("region", name="Webhook Sample hook")
        hook.get_by_role("button", name="Delete").click()
        expect(hook).to_have_count(0)

        # SLA targets.
        self._open(page, "sla")
        target = page.locator("input[type=number]").first
        target.fill("99.5")
        self._click(page, "Save targets")
        self._saved(page)
        expect(target).to_have_value(re.compile(r"^99\.50*$"))

        # Single sign-on: the client secret is stored and not shown again.
        self._open(page, "sso")
        page.locator("#OIDC_ISSUER").fill("https://id.example.com")
        page.locator("#OIDC_CLIENT_ID").fill("sample-client")
        page.locator("input[name=OIDC_CLIENT_SECRET]").fill("sample-client-secret")
        page.locator("#OIDC_ADMIN_EMAILS").fill(ADMIN_EMAIL)
        self._click(page, "Save changes")
        self._saved(page)
        expect(page.locator("#OIDC_CLIENT_ID")).to_have_value("sample-client")
        self.assertNotIn("sample-client-secret", page.content())

        # TLS: a new self-signed certificate keeps the previous one.
        self._open(page, "tls")
        self._click(page, "Make a new self-signed certificate")
        expect(page.get_by_text("HTTPS certificate updated.")).to_be_visible()
        expect(page.get_by_role("button", name="Restore the previous certificate")).to_be_visible()

        # API tokens: create, then revoke.
        self._open(page, "tokens")
        page.locator("#t-name").fill("Sample token")
        self._click(page, "Create token")
        expect(page.locator("#token-value")).not_to_be_empty()
        self._click(page, "Revoke")
        expect(page.get_by_text("Revoked Sample token.")).to_be_visible()
        page.locator("#s-name").fill("Sample service")
        page.locator("#s-email").fill("service@example.com")
        self._click(page, "Add service account")
        expect(page.get_by_text("Added service account Sample service.")).to_be_visible()

    def test_viewer_has_no_settings(self):
        expect = self.expect
        admin = self._page()
        self._sign_in(admin, ADMIN_EMAIL)
        admin.goto("/settings/users?add=1")
        if not admin.locator("#n-name").is_visible():
            admin.get_by_role("link", name=re.compile("Add")).first.click()
        admin.locator("#n-name").fill("Sample Viewer")
        admin.locator("#n-email").fill(VIEWER_EMAIL)
        admin.locator("#n-role").select_option("viewer")
        self._click(admin, "Create setup link")
        link = admin.locator("#setup-link").inner_text().strip()

        viewer = self._page()
        viewer.goto(link)
        viewer.locator("#password").fill(PASSWORD)
        viewer.locator("#confirm").fill(PASSWORD)
        self._click(viewer, "Save password and sign in")
        expect(viewer.locator(".badge.role-viewer")).to_have_text("Viewer")

        for path in ("/", "/history"):
            viewer.goto(path)
            expect(viewer.get_by_role("button", name="Sign out").first).to_be_attached()
            expect(viewer.locator('a[href^="/settings"]')).to_have_count(0)

        # Asked for directly, so the expected 403 is not a page error.
        for slug in ("", *PAGES):
            path = f"/settings/{slug}".rstrip("/")
            response = viewer.request.get(path, max_redirects=0)
            if slug:
                self.assertEqual(response.status, 403, path)
            else:
                self.assertIn(response.status, (302, 403), path)
        csrf = viewer.locator("input[name=csrf]").first.get_attribute("value")
        refused = viewer.request.post("/settings/users/new", form={
            "csrf": csrf, "name": "Extra", "email": "extra@example.com", "role": "admin"})
        self.assertEqual(refused.status, 403)
        admin.goto("/settings/users")
        expect(admin.get_by_text("extra@example.com")).to_have_count(0)


if __name__ == "__main__":
    unittest.main()
