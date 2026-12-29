"""Real-browser layout checks at phone widths (360 and 390 px) and at desktop
(1280 px) for the screens that had only desktop browser coverage: sign-in,
first-run setup, the dashboard, History, the Settings pages for SLA,
single sign-on, TLS, API tokens, users, channels and providers, and the
expired welcome link. Each page must load without
JavaScript errors, show its main content, and not scroll sideways.

Uses the in-memory harness from test_browser_screens, so no Postgres is needed.
Skipped when Playwright or Chromium is not installed; with
SKYFARER_REQUIRE_BROWSER=1 it fails instead.
Run with: python -m unittest tests.test_browser_phone_screens"""
import re
import unittest

try:
    from tests.test_browser_screens import BrowserBase
except ImportError:  # run as: python -m unittest discover tests
    from test_browser_screens import BrowserBase

WIDTHS = (360, 390, 1280)

SETTINGS_HEADINGS = {
    "sla": "SLA targets",
    "sso": "Single sign-on",
    "tls": "TLS certificate",
    "tokens": "API tokens",
    "users": "Users and access",
    "channels": "Channels",
    "providers": "Providers and regions",
}


class _Layout(BrowserBase):
    """Opens a fresh page at a width and checks it has no sideways scroll."""

    def _at(self, width, signed_in):
        page = self._page(signed_in=signed_in)
        page.set_viewport_size({"width": width, "height": 800})
        return page

    def _no_sideways_scroll(self, page):
        overflow = page.evaluate(
            "document.documentElement.scrollWidth - document.documentElement.clientWidth")
        self.assertLessEqual(overflow, 0, f"page scrolls sideways at {page.viewport_size}")


class SignInLayout(_Layout):
    user_count_value = 1

    def test_sign_in_form_fits(self):
        from playwright.sync_api import expect
        for width in WIDTHS:
            with self.subTest(width=width):
                page = self._at(width, signed_in=False)
                page.goto(f"{self.base}/login")
                expect(page.locator("input[name=email]")).to_be_visible()
                expect(page.locator("input[name=password]")).to_be_visible()
                self._no_sideways_scroll(page)
                self.assertNoPageErrors()


class FirstRunSetupLayout(_Layout):
    user_count_value = 0

    def test_setup_form_fits(self):
        from playwright.sync_api import expect
        for width in WIDTHS:
            with self.subTest(width=width):
                page = self._at(width, signed_in=False)
                page.goto(f"{self.base}/setup")
                expect(page.locator("#code")).to_be_visible()
                expect(page.get_by_role("button", name="Create admin account")).to_be_visible()
                self._no_sideways_scroll(page)
                self.assertNoPageErrors()


class SignedInScreensLayout(_Layout):
    user_count_value = 1

    def test_dashboard_and_history_fit(self):
        from playwright.sync_api import expect
        for width in WIDTHS:
            with self.subTest(width=width):
                page = self._at(width, signed_in=True)
                page.goto(f"{self.base}/")
                expect(page.get_by_text(re.compile("^Watching "))).to_be_visible()
                self._no_sideways_scroll(page)

                page.goto(f"{self.base}/history")
                expect(page.get_by_role("link", name="Export CSV").first).to_be_visible()
                self._no_sideways_scroll(page)
                self.assertNoPageErrors()

    def test_settings_pages_fit(self):
        from playwright.sync_api import expect
        for width in WIDTHS:
            for slug, heading in SETTINGS_HEADINGS.items():
                with self.subTest(width=width, page=slug):
                    page = self._at(width, signed_in=True)
                    response = page.goto(f"{self.base}/settings/{slug}")
                    self.assertEqual(response.status, 200, slug)
                    expect(page.get_by_role("heading", level=1)).to_have_text(heading)
                    self._no_sideways_scroll(page)
                    self.assertNoPageErrors()


class ExpiredWelcomeLayout(_Layout):
    user_count_value = 1

    def test_expired_welcome_link_fits(self):
        from playwright.sync_api import expect
        for width in WIDTHS:
            with self.subTest(width=width):
                page = self._at(width, signed_in=False)
                response = page.goto(f"{self.base}/welcome/not-a-real-link")
                self.assertEqual(response.status, 404)
                expect(page.get_by_role("heading", level=1)).to_have_text("This link has expired")
                self._no_sideways_scroll(page)
                self.assertNoPageErrors()


class CatalogueLayout(_Layout):
    """The built-in catalogue sheet on Providers: 26 services, filters and search,
    with no sideways scroll on phones. Also saves a 390 px screenshot when
    SKYFARER_SHOTS is set."""

    user_count_value = 1

    def test_catalogue_sheet_fits_and_filters(self):
        import os
        from playwright.sync_api import expect
        for width in WIDTHS:
            with self.subTest(width=width):
                page = self._at(width, signed_in=True)
                page.goto(f"{self.base}/settings/providers")
                sheet = page.locator("#catalogue-sheet")
                visible = sheet.locator(".cat-row:visible")
                expect(sheet).to_be_hidden()
                page.get_by_role("button", name="Built-in catalogue").click()
                expect(sheet).to_be_visible()
                self.assertEqual(sheet.locator(".cat-row").count(), 26)
                expect(visible).to_have_count(26)
                self._no_sideways_scroll(page)
                page.get_by_label("Search").fill("stripe")
                expect(visible).to_have_count(1)
                page.get_by_label("Search").fill("")
                sheet.get_by_role("button", name="Data", exact=True).click()
                expect(visible).to_have_count(7)
                sheet.get_by_role("button", name="All", exact=True).click()
                expect(visible).to_have_count(26)
                self._no_sideways_scroll(page)
                self.assertNoPageErrors()
                shots = os.getenv("SKYFARER_SHOTS")
                if shots and width == 390:
                    page.screenshot(path=os.path.join(shots, "catalogue-390.png"))


if __name__ == "__main__":
    unittest.main()
