"""GH #57 (review): a 99.999 availability target is accepted by the browser,
saved as typed, and shown as typed on the SLA page and the History page.
Runs the real app in Chromium with the database replaced by a small in-memory
store. Skipped when Playwright or Chromium is not installed; with
SKYFARER_REQUIRE_BROWSER=1 it fails instead.
Run with: python -m unittest discover tests"""
import os
import sys
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import admin  # noqa: E402
import dashboard  # noqa: E402
import settings  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

ADMIN = {"id": 1, "email": "admin@example.test", "name": "Sample Admin",
         "role": "admin", "kind": "user"}
CSRF = "test-csrf-token"


class FakeConn:
    def rollback(self):
        pass

    def commit(self):
        pass


class FakeDb:
    def __init__(self):
        self.store = {}

    def __call__(self):
        return _Ctx()


class _Ctx:
    def __enter__(self):
        return FakeConn()

    def __exit__(self, *exc):
        return False


def _unavailable(reason):
    """Skip, except where the browser tests must run (CI)."""
    if os.getenv("SKYFARER_REQUIRE_BROWSER") == "1":
        raise AssertionError(reason)
    raise unittest.SkipTest(reason)


class SlaBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            _unavailable("playwright not installed")
        cls._pw = sync_playwright().start()
        try:
            cls.browser = cls._pw.chromium.launch()
        except Exception as exc:  # no Chromium binary here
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
        app = dashboard.app
        app.secret_key = "test-only"
        app.config.update(TESTING=True)
        self.server = make_server("127.0.0.1", 0, app)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        patches = [
            mock.patch.object(dashboard.db, "get_conn", FakeDb()),
            mock.patch.object(settings, "apply", side_effect=lambda conn: dict(self.store)),
            mock.patch.object(settings, "user_count", return_value=1),
            mock.patch.object(settings, "user", return_value=ADMIN),
            mock.patch.object(settings, "load", side_effect=lambda conn: dict(self.store)),
            mock.patch.object(settings, "save", side_effect=self._save),
            mock.patch.object(dashboard, "_query", return_value=[]),
            mock.patch.object(dashboard, "_provider_resources",
                              return_value={"AWS": {"us-east-1": 1}}),
            mock.patch.object(admin, "_ensure_bootstrapped", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["uid"] = ADMIN["id"]
                sess["csrf"] = CSRF
        self.session_cookie = self._cookie(app)

    def _save(self, conn, changes, actor, **kw):
        for key, value in changes.items():
            if value is None:
                self.store.pop(key, None)
            else:
                self.store[key] = value
        return []

    def _cookie(self, app):
        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["uid"] = ADMIN["id"]
                sess["csrf"] = CSRF
            c.get("/settings/sla")
            return c.get_cookie("session").value

    def _page(self, playwright_browser):
        context = playwright_browser.new_context()
        context.add_cookies([{"name": "session", "value": self.session_cookie,
                              "url": f"http://127.0.0.1:{self.port}"}])
        return context.new_page()

    def test_99999_is_accepted_saved_and_shown(self):
        page = self._page(self.browser)
        base = f"http://127.0.0.1:{self.port}"
        page.goto(f"{base}/settings/sla")
        field = page.locator('input[name^="SLA_TARGET_"]').first
        field.fill("99.999")
        self.assertTrue(field.evaluate("el => el.checkValidity()"),
                        "the browser must accept 99.999")
        page.get_by_role("button", name="Save targets").click()
        page.wait_for_load_state()
        self.assertIn("99.999", " ".join(self.store.values()))
        self.assertNotIn("100.00", " ".join(self.store.values()))
        self.assertIn("99.999", page.content())
        page.goto(f"{base}/history")
        self.assertIn("99.999%", page.content())
        self.assertNotIn("100.00%", page.content())

    def test_more_than_four_decimals_is_refused(self):
        page = self._page(self.browser)
        base = f"http://127.0.0.1:{self.port}"
        page.goto(f"{base}/settings/sla")
        field = page.locator('input[name^="SLA_TARGET_"]').first
        field.fill("99.99999")
        page.get_by_role("button", name="Save targets").click()
        page.wait_for_load_state()
        self.assertEqual(self.store, {})
        self.assertIn("four decimal places", page.content())


if __name__ == "__main__":
    unittest.main()
