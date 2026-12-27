"""GH #56: an emptied list field whose default is not empty is refused, not reverted.
Run with: python -m unittest discover tests"""
import os
import sys
import unittest
from unittest import mock

from flask import Flask

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import admin  # noqa: E402
import settings  # noqa: E402


class EmptiedTags(unittest.TestCase):
    def test_empty_tags_are_refused_and_nothing_is_saved(self):
        c = settings.CHANNEL_BY_ID["freshdesk"]
        key = "FRESHDESK_TAGS"
        data = {f.key: "x" for f in c.fields if f.kind != "list"}
        data[key] = ""
        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY="test-only")
        with mock.patch.object(admin, "channels", return_value="errors") as channels, \
                mock.patch.object(admin.settings, "save") as save, \
                app.test_request_context(f"/settings/channels/{c.id}", method="POST", data=data):
            self.assertEqual(admin.channel_save(c.id), "errors")
        errors = channels.call_args.kwargs["errors"]
        self.assertTrue(any("cannot be empty" in e and c.name in e for e in errors), errors)
        save.assert_not_called()


class EmptiedTagsApi(unittest.TestCase):
    """GH #56: the API PATCH refuses an emptied list field the same way as the screen."""

    def test_api_empty_tags_are_refused(self):
        import api
        c = settings.CHANNEL_BY_ID["freshdesk"]
        for empty in ([], ""):
            proposed, errors = api._clean_channel(c, {"FRESHDESK_TAGS": empty})
            self.assertTrue(any("cannot be empty" in e for e in errors), (empty, errors))
        proposed, errors = api._clean_channel(c, {"FRESHDESK_TAGS": ["urgent"]})
        self.assertEqual(errors, [])
        self.assertEqual(proposed["FRESHDESK_TAGS"], "urgent")


if __name__ == "__main__":
    unittest.main()
