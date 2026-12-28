"""GH #84: the built-in catalogue of status feeds (no database needed)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import catalogue  # noqa: E402
import custom_feeds  # noqa: E402


class CatalogueEntries(unittest.TestCase):
    def test_every_address_is_a_plain_https_page(self):
        for entry in catalogue.ENTRIES:
            with self.subTest(entry.name):
                self.assertEqual(custom_feeds.base_url(entry.url), entry.url)

    def test_names_and_addresses_are_unique(self):
        self.assertEqual(len({e.name for e in catalogue.ENTRIES}), len(catalogue.ENTRIES))
        self.assertEqual(len({e.url for e in catalogue.ENTRIES}), len(catalogue.ENTRIES))

    def test_every_tag_is_one_of_the_filter_tags(self):
        for entry in catalogue.ENTRIES:
            with self.subTest(entry.name):
                self.assertTrue(entry.tags)
                self.assertTrue(set(entry.tags) <= set(catalogue.TAGS))

    def test_the_checked_list_has_24_services(self):
        self.assertEqual(len(catalogue.ENTRIES), 24)


class CatalogueMarking(unittest.TestCase):
    def test_an_added_address_is_marked_added_and_stays_listed(self):
        rows = catalogue.marked(["https://STATUS.npmjs.org/"])
        self.assertEqual(len(rows), len(catalogue.ENTRIES))
        added = [r["name"] for r in rows if r["added"]]
        self.assertEqual(added, ["npm"])

    def test_nothing_added_marks_nothing(self):
        self.assertFalse(any(r["added"] for r in catalogue.marked([])))

    def test_rows_show_the_host_and_tags(self):
        row = next(r for r in catalogue.marked([]) if r["name"] == "npm")
        self.assertEqual(row["host"], "status.npmjs.org")
        self.assertEqual(row["tags"], ["Developer"])


if __name__ == "__main__":
    unittest.main()
