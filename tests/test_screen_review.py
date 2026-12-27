"""Overview screen review (#49, #53): plain empty-state wording, the phone KPI
grid and date row, desktop search beside the nav, and the not-watched count.
Text checks use the Flask view with the database mocked out. Layout checks
open the rendered page in Chromium at 1100 px (desktop) and 390 px (phone)
with sample data. Run with: python -m unittest discover tests
Set SKYFARER_SHOTS=/some/dir to also save screenshots."""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import g  # noqa: E402

import dashboard  # noqa: E402

ADMIN = {"id": 1, "email": "admin@example.test", "name": "Sample Admin",
         "role": "admin", "kind": "user"}

NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)

SUMMARY = {
    "open_count": 2, "open_providers": ["Alpha", "Beta"], "maint_count": 1,
    "scheduled_count": 0, "created_24h": 1, "created_30d": 9,
    "undelivered": 0, "undelivered_channels": [], "last_poll": None,
}
PROVIDERS_ON = [{"name": "DigitalOcean", "label": "DigitalOcean", "tone": "good",
                 "status": "Operational", "regions": "LON1", "discovered": ""}]
PROVIDERS_OFF = ["Alpha", "Beta", "Gamma", "Delta", "Epsilon"]


def _render(providers, providers_off, incidents=(), user=None):
    """Run the Overview view with every database read replaced by sample data."""
    dashboard.app.secret_key = "test-only"
    patches = [
        mock.patch.object(dashboard, "fetch_summary", return_value=dict(SUMMARY)),
        mock.patch.object(dashboard, "fetch_providers",
                          return_value=(providers, providers_off)),
        mock.patch.object(dashboard, "fetch_incidents", return_value=list(incidents)),
        mock.patch.object(dashboard, "fetch_channels", return_value=[]),
        mock.patch.object(dashboard, "fetch_poll_bars", return_value=([], [])),
        mock.patch.object(dashboard, "fetch_poll_log", return_value=[]),
        mock.patch.object(dashboard, "fetch_notifications", return_value=[]),
        mock.patch.object(dashboard, "poll_interval", return_value=60),
        mock.patch.object(dashboard, "_provider_resources", return_value={}),
        mock.patch.object(dashboard.feeds, "watched_regions", return_value={}),
    ]
    for p in patches:
        p.start()
    try:
        with dashboard.app.test_request_context("/"):
            g.user = user          # the header shows the account and Settings only when signed in
            return dashboard.index()
    finally:
        for p in patches:
            p.stop()


class OverviewWording(unittest.TestCase):
    def test_empty_providers_say_what_to_do_in_plain_words(self):
        html = _render([], [])
        self.assertIn("No provider has regions set yet.", html)
        self.assertNotIn(".env", html)
        self.assertNotIn("*_REGIONS", html)

    def test_no_providers_and_no_incidents_explains_the_watch_list(self):
        html = _render([], [])
        self.assertIn("Not watching any providers yet. Add a region in Settings to start.", html)
        self.assertNotIn("No incidents match this filter.", html)

    def test_not_watched_is_a_count_with_the_list_one_tap_away(self):
        html = _render(PROVIDERS_ON, PROVIDERS_OFF)
        self.assertIn("Not watched: 5", html)
        self.assertIn("Show full list", html)
        self.assertIn("Alpha, Beta, Gamma, Delta, Epsilon", html)


def _layout_checks(page, width):
    """Return the measurements the phone and desktop layouts are judged on."""
    return page.evaluate("""() => {
        const box = (sel) => { const el = document.querySelector(sel);
            if (!el) return null; const r = el.getBoundingClientRect();
            return {x: r.x, y: r.y, w: r.width, h: r.height}; };
        const kpis = getComputedStyle(document.querySelector('.kpis')).gridTemplateColumns;
        return {
            overflow: document.documentElement.scrollWidth - window.innerWidth,
            kpiColumns: kpis.split(' ').length,
            navY: box('nav.sections a').y,
            searchY: box('.search').y,
            applyW: box('.custom button').w,
            customW: box('.custom').w,
        };
    }""")


@unittest.skipUnless(os.environ.get("SKYFARER_BROWSER_TESTS", "1") == "1",
                     "browser tests disabled")
class OverviewLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("playwright not installed")
        cls._pw = sync_playwright().start()
        try:
            cls.browser = cls._pw.chromium.launch()
        except Exception as exc:  # pragma: no cover
            cls._pw.stop()
            raise unittest.SkipTest(f"chromium not available: {exc}")
        cls.html = _render(PROVIDERS_ON, PROVIDERS_OFF, user=ADMIN)
        cls.css = os.path.join(ROOT, "static", "skyfarer.css")
        cls.shots = os.environ.get("SKYFARER_SHOTS")
        cls.tmp = tempfile.mkdtemp(prefix="skyfarer-layout-")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()
        for name in os.listdir(cls.tmp):
            os.remove(os.path.join(cls.tmp, name))
        os.rmdir(cls.tmp)

    def _open(self, width):
        page = self.browser.new_page(viewport={"width": width, "height": 900})
        # Serve the page from memory; fonts are not needed for layout.
        page.route("https://fonts.googleapis.com/**", lambda r: r.abort())
        html = self.html.replace('href="/static/skyfarer.css"',
                                 f'href="{os.path.basename(self.css)}"')
        # A file page can load the stylesheet next to it; set_content cannot.
        path = os.path.join(self.tmp, f"overview-{width}.html")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(html)
        with open(self.css, "rb") as src, \
                open(os.path.join(self.tmp, os.path.basename(self.css)), "wb") as dst:
            dst.write(src.read())
        page.goto(f"file://{path}")
        return page

    def test_phone_layout(self):
        page = self._open(390)
        m = _layout_checks(page, 390)
        self.assertEqual(m["overflow"], 0, "no sideways scrolling on a phone")
        self.assertEqual(m["kpiColumns"], 2, "KPIs in a 2 by 2 grid")
        self.assertAlmostEqual(m["applyW"], m["customW"], delta=2,
                               msg="Apply sits on its own full-width row")
        if self.shots:
            page.screenshot(path=os.path.join(self.shots, "overview-390.png"), full_page=True)
        page.close()

    def test_desktop_search_beside_nav_signed_in(self):
        for width in (900, 1100):
            with self.subTest(width=width):
                page = self._open(width)
                m = page.evaluate("""() => {
                    const r = (s) => document.querySelector(s).getBoundingClientRect();
                    return {overflow: document.documentElement.scrollWidth - window.innerWidth,
                            headerH: r('header.top').height,
                            navY: r('nav.sections a').y,
                            searchY: r('.search').y,
                            settingsShown: !!document.querySelector('nav.sections a[href*="providers"]'),
                            // Every nav link must be clear of the search box (no link hidden under it).
                            overlap: [...document.querySelectorAll('nav.sections a')].some(a => {
                                const l = a.getBoundingClientRect(), q = document.querySelector('.search').getBoundingClientRect();
                                return l.right > q.left && l.left < q.right && l.bottom > q.top && l.top < q.bottom; })};
                }""")
                self.assertEqual(m["overflow"], 0, "no sideways scrolling")
                self.assertTrue(m["settingsShown"], "signed-in admin sees the Settings link")
                self.assertLess(m["headerH"], 140, "header is at most two rows (nav, then search and account)")
                self.assertFalse(m["overlap"], "no nav link is hidden under the search box")
                if self.shots:
                    page.screenshot(path=os.path.join(self.shots, f"overview-{width}.png"), full_page=True)
                page.close()


    def test_phone_header_is_one_row_with_menu_and_search_icon(self):
        page = self._open(390)
        m = page.evaluate("""() => {
            const vis = (sel) => { const el = document.querySelector(sel);
                return !!el && getComputedStyle(el).display !== 'none'; };
            const h = document.querySelector('header.top').getBoundingClientRect().height;
            return {height: h, navShown: vis('nav.sections'), menu: vis('.menu-btn'),
                    search: vis('.search-btn'), searchForm: vis('.tools .search'),
                    overflow: document.documentElement.scrollWidth - window.innerWidth};
        }""")
        self.assertLess(m["height"], 80, "header stays on one row when the menu is closed")
        self.assertFalse(m["navShown"], "the links are behind Menu on a phone")
        self.assertTrue(m["menu"] and m["search"], "Menu and the search icon are shown")
        self.assertFalse(m["searchForm"], "the search box waits behind the icon")
        self.assertEqual(m["overflow"], 0)
        page.click(".menu-btn")
        self.assertTrue(page.is_visible("nav.sections a"), "Menu shows the section links")
        page.click(".search-btn")
        self.assertTrue(page.is_visible(".tools .search input"), "the search icon opens the search box")
        if self.shots:
            page.screenshot(path=os.path.join(self.shots, "header-390.png"))
        page.close()

    def test_desktop_header_is_unchanged_by_the_phone_menu(self):
        page = self._open(1100)
        shown = page.evaluate("""() => ({nav: getComputedStyle(document.querySelector('nav.sections')).display,
            menu: getComputedStyle(document.querySelector('.menu-btn')).display,
            search: getComputedStyle(document.querySelector('.search-btn')).display})""")
        self.assertNotEqual(shown["nav"], "none")
        self.assertEqual(shown["menu"], "none")
        self.assertEqual(page.locator(".nav-signout").evaluate("el => getComputedStyle(el).display"), "none",
                         "only the account block has Sign out on a desktop")
        self.assertEqual(shown["search"], "none")
        page.close()


class PhoneHeaderSignedIn(unittest.TestCase):
    """Signed in on a phone, the header's Menu and search icon must be tappable
    and the nav must open (the account block must not cover them)."""

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("playwright not installed")
        cls._pw = sync_playwright().start()
        try:
            cls.browser = cls._pw.chromium.launch()
        except Exception as exc:  # pragma: no cover
            cls._pw.stop()
            raise unittest.SkipTest(f"chromium not available: {exc}")
        cls.html = _render(PROVIDERS_ON, PROVIDERS_OFF, user=ADMIN)
        cls.tmp = tempfile.mkdtemp(prefix="skyfarer-header-")
        with open(os.path.join(ROOT, "static", "skyfarer.css"), "rb") as src, \
                open(os.path.join(cls.tmp, "skyfarer.css"), "wb") as dst:
            dst.write(src.read())

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()
        for name in os.listdir(cls.tmp):
            os.remove(os.path.join(cls.tmp, name))
        os.rmdir(cls.tmp)

    def _page(self, width, html=None):
        page = self.browser.new_page(viewport={"width": width, "height": 800})
        page.route("https://fonts.googleapis.com/**", lambda r: r.abort())
        path = os.path.join(self.tmp, f"page-{width}.html")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write((html or self.html).replace('href="/static/skyfarer.css"', 'href="skyfarer.css"'))
        page.goto(f"file://{path}")
        return page

    def test_menu_and_search_tap_at_phone_widths(self):
        for width in (360, 390):
            with self.subTest(width=width):
                page = self._page(width)
                page.click(".menu-btn", timeout=3000)          # fails if something covers it
                self.assertTrue(page.is_visible("nav.sections a"), "Menu opens the links")
                page.click(".menu-btn", timeout=3000)          # close again
                page.click(".search-btn", timeout=3000)
                self.assertTrue(page.is_visible(".tools .search input"), "the icon opens search")
                right = page.evaluate("() => document.querySelector('.tools .search').getBoundingClientRect().right")
                self.assertLessEqual(right, width, "open search box stays on screen")
                if self.shots_dir():
                    page.screenshot(path=os.path.join(self.shots_dir(), f"header-signed-in-{width}.png"))
                page.close()

    def test_search_icon_hidden_where_there_is_no_search_box(self):
        """Pages built on base.html with no search block (History, Settings) get no icon;
        a page that provides a search form still gets one."""
        from flask import g, render_template_string
        dashboard.app.secret_key = "test-only"
        cases = {
            "no search block": '{% extends "base.html" %}',
            "with search block": '{% extends "base.html" %}{% block search %}'
                                 '<form class="search" method="get" action="/"><input name="q"></form>'
                                 '{% endblock %}',
        }
        for name, template in cases.items():
            with self.subTest(page=name):
                with dashboard.app.test_request_context("/"):
                    g.user = ADMIN
                    html = render_template_string(template)
                page = self._page(390, html=html)
                has_icon = page.locator(".search-btn").count() > 0
                page.close()
                self.assertEqual(has_icon, name == "with search block")

    @staticmethod
    def shots_dir():
        return os.environ.get("SKYFARER_SHOTS")


if __name__ == "__main__":
    unittest.main()
