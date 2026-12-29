"""Sign-in "next" targets must stay on this site.

Browsers treat a backslash as a slash and drop tabs and newlines, so
"/\\evil.example" and "/\\t/evil.example" both send the user off the site."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import admin  # noqa: E402


class SafeNextTest(unittest.TestCase):
    def test_leaving_the_site_falls_back_to_home(self):
        for target in [
            "//evil.example",
            "/\\evil.example",
            "/\\\\evil.example",
            "/\\/evil.example",
            "/\t/evil.example",
            "/\n/evil.example",
            "/\r/evil.example",
            "/\x00/evil.example",
            "https://evil.example",
            "evil.example",
            "",
            None,
        ]:
            with self.subTest(target=target):
                self.assertEqual(admin._safe_next(target), "/")

    def test_paths_on_the_site_are_kept(self):
        self.assertEqual(admin._safe_next("/settings"), "/settings")
        self.assertEqual(admin._safe_next("/history?x=1"), "/history?x=1")
        self.assertEqual(admin._safe_next("/settings?"), "/settings")


if __name__ == "__main__":
    unittest.main()
