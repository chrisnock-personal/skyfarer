"""Browser check for SKYFARER_LOG_MAX_MB and SKYFARER_SAVED_MAX_MB on /settings/providers (#98)."""
import contextlib
import os
import sys
import threading
import unittest
from unittest import mock

from werkzeug.serving import make_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import admin  # noqa: E402
import dashboard  # noqa: E402
import settings  # noqa: E402

ADMIN = {"id": "u1", "email": "admin@example.com", "role": "admin", "name": "Admin"}
CSRF = "sample-csrf-token"


class _FakeCursor:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a, **kw):
        return None

    def fetchone(self):
        return None


class _FakeConn:
    def cursor(self):
        return _FakeCursor()


class RetentionCapsBrowserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            if os.getenv("SKYFARER_REQUIRE_BROWSER") == "1":
                raise
            raise unittest.SkipTest("playwright not installed")
        cls.store = {"SKYFARER_LOG_MAX_MB": "200", "SKYFARER_SAVED_MAX_MB": "2048", "AWS_STALE_DAYS": "7"}
        cls.app = dashboard.app
        cls.app.secret_key = "test-only"
        cls.app.config.update(TESTING=True)

        @contextlib.contextmanager
        def fake_conn():
            yield _FakeConn()

        def fake_save(conn, changes, actor, **kw):
            for k, v in changes.items():
                if v is None:
                    cls.store.pop(k, None)
                else:
                    cls.store[k] = v
            return [f"{k}={v}" for k, v in changes.items()]

        cls.patches = [
            mock.patch.object(dashboard.db, "get_conn", side_effect=fake_conn),
            mock.patch.object(dashboard.db, "provider_resources", return_value={}),
            mock.patch.object(settings, "apply", side_effect=lambda conn: dict(cls.store)),
            mock.patch.object(settings, "user_count", return_value=1),
            mock.patch.object(settings, "user", return_value=ADMIN),
            mock.patch.object(settings, "load", side_effect=lambda conn, unreadable=None: dict(cls.store)),
            mock.patch.object(settings, "save", side_effect=fake_save),
            mock.patch.object(settings, "secret_meta", return_value={}),
            mock.patch.object(settings.custom_feeds, "rows", return_value=[]),
            mock.patch.object(admin, "_ensure_bootstrapped", return_value=None),
            mock.patch.object(admin, "_saved_message"),
        ]
        for p in cls.patches:
            p.start()
        with cls.app.test_client() as c:
            with c.session_transaction() as sess:
                sess["uid"] = ADMIN["id"]
                sess["csrf"] = CSRF
            c.get("/settings/providers")
            cookie = c.get_cookie("session")
            cls.session_val = cookie.value if cookie else ""

        cls.server = make_server("127.0.0.1", 0, cls.app)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "browser"):
            cls.browser.close()
        if hasattr(cls, "pw"):
            cls.pw.stop()
        if hasattr(cls, "server"):
            cls.server.shutdown()
        for p in reversed(getattr(cls, "patches", [])):
            p.stop()

    def test_retention_caps_render_and_save_at_phone_and_desktop_widths(self):
        for width in (360, 390, 1280):
            with self.subTest(width=width):
                ctx = self.browser.new_context(viewport={"width": width, "height": 900})
                if self.session_val:
                    ctx.add_cookies([{"name": "session", "value": self.session_val, "url": self.base}])
                page = ctx.new_page()
                page.goto(f"{self.base}/settings/providers", wait_until="load")
                log_input = page.get_by_label("Poll log size cap (MB)")
                saved_input = page.get_by_label("Finished notifications size cap (MB)")
                self.assertEqual(log_input.input_value(), "200")
                self.assertEqual(saved_input.input_value(), "2048")
                overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
                self.assertLessEqual(overflow, 1)
                if width == 1280:
                    log_input.fill("350")
                    saved_input.fill("4096")
                    page.get_by_role("button", name="Save changes").click()
                    page.wait_for_load_state("load")
                    self.assertEqual(self.store["SKYFARER_LOG_MAX_MB"], "350")
                    self.assertEqual(self.store["SKYFARER_SAVED_MAX_MB"], "4096")
                ctx.close()


if __name__ == "__main__":
    unittest.main()
