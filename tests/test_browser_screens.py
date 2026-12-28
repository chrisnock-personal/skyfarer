"""GH #51 (first part): real-browser checks for first-run setup, login, the
dashboard filters and the History CSV export. The app runs in Chromium on a
local port; the database is replaced by a small in-memory store, so no
Postgres is needed. The test fails if a page throws a JavaScript error.
Skipped when Playwright or Chromium is not installed; with
SKYFARER_REQUIRE_BROWSER=1 it fails instead.
Run with: python -m unittest tests.test_browser_screens"""
import os
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import admin  # noqa: E402
import dashboard  # noqa: E402
import db  # noqa: E402
import settings  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

ADMIN = {"id": 1, "email": "admin@example.test", "name": "Sample Admin",
         "role": "admin", "kind": "user"}
CSRF = "test-csrf-token"
SETUP_CODE = "sample-setup-code"
PASSWORD = "sample-password-123"


class _Conn:
    def cursor(self, *args, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args, **kwargs):
        return None

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def rollback(self):
        pass

    def commit(self):
        pass


class _Ctx:
    def __enter__(self):
        return _Conn()

    def __exit__(self, *exc):
        return False


def _fake_get_conn():
    return _Ctx()


def _unavailable(reason):
    """Skip, except where the browser tests must run (CI)."""
    if os.getenv("SKYFARER_REQUIRE_BROWSER") == "1":
        raise AssertionError(reason)
    raise unittest.SkipTest(reason)


class BrowserBase(unittest.TestCase):
    """Starts Chromium once for the class and the app once per test."""

    user_count_value = 1

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            _unavailable("playwright not installed")
        cls._pw = sync_playwright().start()
        try:
            cls.browser = cls._pw.chromium.launch()
        except Exception as exc:  # Chromium binary missing
            cls._pw.stop()
            _unavailable(f"chromium not available: {exc}")

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "browser"):
            cls.browser.close()
        if hasattr(cls, "_pw"):
            cls._pw.stop()

    def setUp(self):
        self.store = {}
        self.created = []
        app = dashboard.app
        app.secret_key = "test-only"
        app.config.update(TESTING=True)
        self.server = make_server("127.0.0.1", 0, app)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.port}"
        patches = [
            mock.patch.object(dashboard.db, "get_conn", _fake_get_conn),
            mock.patch.object(admin.db, "get_conn", _fake_get_conn),
            mock.patch.object(db, "get_conn", _fake_get_conn),
            mock.patch.object(db, "setup_code", return_value=SETUP_CODE),
            mock.patch.object(db, "clear_setup_code", return_value=None),
            mock.patch.object(db, "lock_login", return_value=None),
            mock.patch.object(db, "login_failures", return_value=0),
            mock.patch.object(db, "login_failed", return_value=None),
            mock.patch.object(db, "login_succeeded", return_value=None),
            mock.patch.object(db, "held_alert_count", return_value=0),
            mock.patch.object(settings, "apply", side_effect=lambda *a, **k: dict(self.store)),
            mock.patch.object(settings, "load", side_effect=lambda *a, **k: dict(self.store)),
            mock.patch.object(settings, "save", side_effect=self._save),
            mock.patch.object(settings, "user_count", side_effect=lambda conn: self.user_count_value),
            mock.patch.object(settings, "user", return_value=ADMIN),
            mock.patch.object(settings, "imported_summary", return_value="nothing set"),
            mock.patch.object(settings, "check_login", side_effect=self._check_login),
            mock.patch.object(settings, "create_user", side_effect=self._create_user),
            mock.patch.object(dashboard, "_query", side_effect=self._query),
            mock.patch.object(dashboard, "_provider_resources",
                              return_value={"AWS": {"us-east-1": 1}}),
            mock.patch.object(admin, "_ensure_bootstrapped", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    # Fakes for the settings and dashboard queries.
    def _save(self, conn, changes, actor, **kw):
        for key, value in changes.items():
            if value is None:
                self.store.pop(key, None)
            else:
                self.store[key] = value
        return []

    def _check_login(self, conn, email, password):
        if self.user_count_value and email == ADMIN["email"] and password == PASSWORD:
            return dict(ADMIN)
        return None

    def _create_user(self, conn, email, name, role, actor, password=None):
        self.created.append({"email": email, "name": name, "role": role})
        self.user_count_value = 1
        return SimpleNamespace(user_id=ADMIN["id"])

    def _query(self, sql, params=()):
        # The summary query always returns one row; everything else is empty.
        if "open_count" in sql:
            return [{"open_count": 0, "maint_count": 0, "scheduled_count": 0,
                     "total_count": 0, "created_24h": 0, "created_30d": 0,
                     "open_providers": []}]
        return []

    def _page(self, signed_in=False):
        context = self.browser.new_context()
        if signed_in:
            context.add_cookies([{"name": "session", "value": self._session_cookie(),
                                  "url": self.base}])
        page = context.new_page()
        self.errors = []
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        self.addCleanup(context.close)
        return page

    def _session_cookie(self):
        app = dashboard.app
        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["uid"] = ADMIN["id"]
                sess["csrf"] = CSRF
            c.get("/settings/sla")
            return c.get_cookie("session").value

    def assertNoPageErrors(self):
        self.assertEqual(self.errors, [], "the page threw JavaScript errors")


class FirstRunSetup(BrowserBase):
    user_count_value = 0

    def test_wrong_setup_code_is_refused(self):
        page = self._page()
        page.goto(f"{self.base}/setup")
        page.fill("#code", "not-the-code")
        page.fill("#name", "Sample Admin")
        page.fill("#email", "admin@example.test")
        page.fill("#password", PASSWORD)
        page.get_by_role("button", name="Create admin account").click()
        page.wait_for_load_state()
        self.assertIn("That isn't the setup code", page.content())
        self.assertEqual(self.created, [])
        self.assertNoPageErrors()

    def test_setup_with_code_creates_admin_and_opens_providers(self):
        page = self._page()
        page.goto(f"{self.base}/setup")
        page.fill("#code", SETUP_CODE)
        page.fill("#name", "Sample Admin")
        page.fill("#email", "admin@example.test")
        page.fill("#password", PASSWORD)
        page.get_by_role("button", name="Create admin account").click()
        page.wait_for_load_state()
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.created[0]["role"], "admin")
        self.assertIn("/settings/providers", page.url)
        self.assertIn("Your admin account is ready", page.content())
        self.assertNoPageErrors()


class Login(BrowserBase):
    user_count_value = 1

    def test_wrong_password_shows_error(self):
        page = self._page()
        page.goto(f"{self.base}/login")
        page.fill("input[name=email]", ADMIN["email"])
        page.fill("input[name=password]", "wrong-password-123")
        page.get_by_role("button", name="Sign in").click()
        page.wait_for_load_state()
        self.assertIn("don't match an account", page.content())
        self.assertNoPageErrors()

    def test_correct_password_signs_in(self):
        page = self._page()
        page.goto(f"{self.base}/login")
        page.fill("input[name=email]", ADMIN["email"])
        page.fill("input[name=password]", PASSWORD)
        page.get_by_role("button", name="Sign in").click()
        page.wait_for_load_state()
        self.assertNotIn("/login", page.url)
        self.assertNoPageErrors()


class DashboardFilters(BrowserBase):
    user_count_value = 1

    def test_search_keeps_state_and_provider_in_url(self):
        page = self._page(signed_in=True)
        page.goto(f"{self.base}/?state=open&provider=all")
        page.fill("#q", "sample-search")
        page.press("#q", "Enter")
        page.wait_for_load_state()
        self.assertIn("q=sample-search", page.url)
        self.assertIn("state=open", page.url)
        self.assertNoPageErrors()

    def test_custom_date_range_is_applied(self):
        page = self._page(signed_in=True)
        page.goto(f"{self.base}/")
        page.fill("#from", "2026-01-01")
        page.fill("#to", "2026-01-31")
        page.get_by_role("button", name="Apply").click()
        page.wait_for_load_state()
        self.assertIn("range=custom", page.url)
        self.assertIn("from=2026-01-01", page.url)
        self.assertIn("to=2026-01-31", page.url)
        self.assertNoPageErrors()


class HistoryCsv(BrowserBase):
    user_count_value = 1

    def test_export_link_downloads_csv(self):
        page = self._page(signed_in=True)
        page.goto(f"{self.base}/history")
        link = page.get_by_role("link", name="Export CSV").first
        href = link.get_attribute("href")
        self.assertIn("format=csv", href)
        with page.expect_download() as info:
            link.click()
        download = info.value
        self.assertTrue(download.suggested_filename.startswith("skyfarer-history-"))
        self.assertTrue(download.suggested_filename.endswith(".csv"))
        self.assertNoPageErrors()


if __name__ == "__main__":
    unittest.main()
