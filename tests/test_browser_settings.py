"""GH #51: real-browser checks for every Settings page and for what a viewer
sees. The dashboard runs as its own process over HTTPS against a temporary
Postgres database, created for the run and dropped afterwards.

Needs Playwright with Chromium, and SKYFARER_TEST_DATABASE_URL pointing at a
Postgres server whose user may create databases. Without them the tests are
skipped; with SKYFARER_REQUIRE_BROWSER=1 they fail instead.
Run with: python -m unittest tests.test_browser_settings"""
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from urllib.parse import urlsplit, urlunsplit
from urllib.request import urlopen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMIN_EMAIL = "admin@example.com"
VIEWER_EMAIL = "viewer@example.com"
PASSWORD = "sample-password-123"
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
        card.get_by_label("Quiet from").fill("00:00")
        card.get_by_label("Quiet to").fill("23:59")
        card.get_by_role("button", name="Save").click()
        expect(page.get_by_text("Quiet hours saved.")).to_be_visible()
        expect(card.get_by_label("Quiet from")).to_have_value("00:00")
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
        card.get_by_label("Channel quiet from").fill("00:00")
        card.get_by_role("button", name="Save", exact=True).click()
        expect(card.get_by_text("Quiet hours need two different times")).to_be_visible()
        card.get_by_label("Channel quiet from").fill("00:00")
        card.get_by_label("Channel quiet to").fill("23:59")
        card.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text("PagerDuty quiet hours set to 00:00 to 23:59")).to_be_visible()
        expect(card.get_by_label("Channel quiet to")).to_have_value("23:59")
        expect(pause.get_by_text("PagerDuty has its own quiet hours, 00:00 to 23:59")).to_be_visible()
        expect(pause.get_by_text("Active now")).to_be_visible()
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
