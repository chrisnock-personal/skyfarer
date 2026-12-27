"""GH #57: availability targets keep the decimals they were entered with.
Run with: python -m unittest discover tests"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import admin  # noqa: E402


class TargetText(unittest.TestCase):
    def test_keeps_the_decimals_entered(self):
        self.assertEqual(admin.target_text(99.999), "99.999")
        self.assertEqual(admin.target_text(99.9999), "99.9999")
        self.assertEqual(admin.target_text(99.9), "99.90")
        self.assertEqual(admin.target_text(99.95), "99.95")

    def test_whole_numbers_keep_two_decimals(self):
        self.assertEqual(admin.target_text(100), "100.00")
        self.assertEqual(admin.target_text(99), "99.00")


if __name__ == "__main__":
    unittest.main()
