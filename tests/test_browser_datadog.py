"""GH #85: real-browser checks for the Datadog card on Settings > Providers and
for what a viewer sees of it. The card has a site picker instead of a region
list; the viewer card says "No open incident reported" rather than
"Operational", because the feed has no component states.

Uses the in-memory harness from test_browser_screens, so no Postgres is needed.
Skipped when Playwright or Chromium is not installed; with
SKYFARER_REQUIRE_BROWSER=1 it fails instead.
Run with: python -m unittest tests.test_browser_datadog"""
import unittest
from unittest import mock

try:
    from tests.test_browser_screens import BrowserBase
except ImportError:  # run as: python -m unittest discover tests
    from test_browser_screens import BrowserBase

import feeds

WIDTHS = (360, 390, 1280)
SITES = ["US1", "US3", "US5", "EU1", "AP1", "AP2", "UK1", "US1-FED", "US2-FED"]


class DatadogCard(BrowserBase):
    user_count_value = 1

    def _no_sideways_scroll(self, page):
        overflow = page.evaluate(
            "document.documentElement.scrollWidth - document.documentElement.clientWidth")
        self.assertLessEqual(overflow, 0, f"page scrolls sideways at {page.viewport_size}")

    def test_card_offers_the_nine_sites_and_fits_each_width(self):
        from playwright.sync_api import expect
        for width in WIDTHS:
            with self.subTest(width=width):
                page = self._page(signed_in=True)
                page.set_viewport_size({"width": width, "height": 800})
                page.goto(f"{self.base}/settings/providers")
                select = page.locator("#dd-site")
                expect(select).to_be_visible()
                options = select.locator("option").all_text_contents()
                self.assertEqual(options[0], "Choose a site")
                self.assertEqual(options[1:], SITES)
                # The Datadog card has no region list of its own.
                card = page.locator("section[aria-labelledby='p-DATADOG_REGIONS']")
                self.assertEqual(card.locator("[data-add]").count(), 0)
                self._no_sideways_scroll(page)
                self.assertNoPageErrors()

    def test_picking_a_site_shows_its_feed_address(self):
        from playwright.sync_api import expect
        page = self._page(signed_in=True)
        page.goto(f"{self.base}/settings/providers")
        page.select_option("#dd-site", "EU1")
        expect(page.locator("#dd-feed")).to_have_value("https://status.datadoghq.eu/history.rss")
        page.select_option("#dd-site", "US2-FED")
        expect(page.locator("#dd-feed")).to_have_value(
            "https://status.us2.ddog-gov.com/history.rss")
        self.assertNoPageErrors()

    def test_saved_site_is_kept_and_stays_selected(self):
        from playwright.sync_api import expect
        page = self._page(signed_in=True)
        page.goto(f"{self.base}/settings/providers")
        page.select_option("#dd-site", "AP1")
        page.get_by_role("button", name="Save changes").click()
        page.wait_for_load_state()
        self.assertEqual(self.store.get("DATADOG_REGIONS"), "AP1")
        expect(page.locator("#dd-site")).to_have_value("AP1")
        self.assertNoPageErrors()

    def test_viewer_card_says_no_open_incident_reported(self):
        from playwright.sync_api import expect
        with mock.patch.object(feeds, "DATADOG_REGIONS", ["US1"]):
            page = self._page(signed_in=True)
            page.set_viewport_size({"width": 390, "height": 800})
            page.goto(f"{self.base}/")
            card = page.locator("a.card.provider", has_text="Datadog")
            expect(card).to_be_visible()
            expect(card.locator(".status")).to_have_text(feeds.DATADOG_NO_OPEN)
            self.assertNotIn("Operational", card.inner_text())
            self._no_sideways_scroll(page)
            self.assertNoPageErrors()


if __name__ == "__main__":
    unittest.main()
