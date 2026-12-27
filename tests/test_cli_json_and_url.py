"""skyfarer CLI: --json works before and after the subcommand (skyfarer#50), and the default
server URL is the HTTPS address the install serves (skyfarer#50)."""
import os
import unittest
from unittest import mock

import cli


class JsonFlagTests(unittest.TestCase):
    def setUp(self):
        self.parser = cli.build_parser()

    def test_json_after_subcommand(self):
        args = self.parser.parse_args(["incidents", "list", "--state", "open", "--json"])
        self.assertTrue(args.json)

    def test_json_before_subcommand(self):
        self.assertTrue(self.parser.parse_args(["--json", "status"]).json)

    def test_json_off_by_default(self):
        self.assertFalse(self.parser.parse_args(["status"]).json)
        self.assertFalse(self.parser.parse_args(["incidents", "list"]).json)


class DefaultUrlTests(unittest.TestCase):
    def test_default_url_is_https_on_8443(self):
        src = open(os.path.join(os.path.dirname(cli.__file__), "cli.py")).read()
        self.assertIn('"https://127.0.0.1:8443"', src)
        self.assertNotIn('"http://127.0.0.1:8080"', src)


if __name__ == "__main__":
    unittest.main()
